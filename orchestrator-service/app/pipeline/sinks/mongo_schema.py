"""
app/pipeline/sinks/mongo_schema.py
──────────────────────────────────
MongoDB with ``update_strategy: STRATEGY_SCHEMA``: the file says which indexes and validators a database has, and
which changes to its data run once.

    collections:
      users:
        indexes:
          email_1: {keys: [{field: email, order: 1}], unique: true}
        validator:
          required: [email]
          properties: {email: {bsonType: string}}
    migrations:
      "0001_backfill_phone":
        collection: users
        filter: {phone: {$exists: false}}
        update: {$set: {phone: null}}

The rule's destination_template names the **database** (else the datasource's ``database``).

A sync reads what the database holds, then: creates the collections and indexes that are missing, changes a validator
that differs, rebuilds a changed index only when the file marks it ``force: true``, runs the data migrations that
have not run (in the order of their names), and last, with ``prune``, drops the indexes the file does not name. A
collection is never dropped. A sync that fails takes back the indexes and validators it changed; a data migration
that ran stays run, and is recorded in ``_vartrack_migrations`` so it never runs again.

One file should own a collection: with ``prune``, an index another file declares on it is an index this file does not.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Any, Optional

from app.pipeline import readings, transformer
from app.pipeline.sinks.base import UNREADABLE, BaseSink
from app.pipeline.sinks.key_formatter import resolve_destination
from app.tasks.payload import extract_prune_config

logger = logging.getLogger(__name__)

HISTORY = "_vartrack_migrations"
STRATEGY = "STRATEGY_SCHEMA"

_SYSTEM_DATABASES = ("admin", "config", "local")
_REPEATABLE = frozenset({"$set", "$unset", "$rename"})       # running one of these twice leaves what one run leaves
_OPERATORS = _REPEATABLE | {"$inc"}
_JAVASCRIPT = ("$where", "$function", "$accumulator")        # operators that run JavaScript on the server
# Below Celery's soft limit, so the server stops a statement before the worker is stopped waiting for it.
_MIGRATION_SECONDS = 240


class SchemaFileError(ValueError):
    """The file is not a database schema file."""


class SchemaSyncError(RuntimeError):
    """The database cannot be brought to what the file says."""


class DataMigrationsAreNotUndone(RuntimeError):
    """A file's indexes and validators were put back, but its data migrations had already run."""


def database_of(settings: Any, rule_config: dict, tenant_id: str, env: str) -> str:
    """The database a sync of *env* changes: destination_template, else the datasource's database."""
    template = rule_config.get("destination_template") or ""
    if template:
        safe = env.replace("/", "_").replace(".", "_").replace("$", "_").replace("\0", "_")
        return resolve_destination(template, tenant=tenant_id, env=safe)
    return str(settings.get("database") or "vartrack")


# ── The file ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Index:
    keys: tuple[tuple[str, Any], ...]
    unique: bool = False
    sparse: bool = False
    expire_after_seconds: Optional[int] = None
    force: bool = False                  # the file's "yes, rebuild it"
    extra: tuple[str, ...] = ()          # live options the file has no way to say

    def differs_from(self, live: "Index") -> list[str]:
        out = [name for name in ("keys", "unique", "sparse", "expire_after_seconds")
               if getattr(self, name) != getattr(live, name)]
        return out + list(live.extra)


@dataclass(frozen=True)
class Collection_:
    indexes: dict[str, Index]
    validator: Optional[dict]            # None: the file says nothing about it, and it is left as it is


@dataclass(frozen=True)
class Migration:
    id: str
    collection: str
    filter: dict
    update: dict

    @property
    def spec(self) -> str:
        return json.dumps({"collection": self.collection, "filter": self.filter, "update": self.update},
                          sort_keys=True, separators=(",", ":"), default=str)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.spec.encode("utf-8")).hexdigest()

    @property
    def repeatable(self) -> bool:
        return set(self.update) <= _REPEATABLE


def _mapping(value: Any, where: str, allowed: Optional[tuple[str, ...]] = None) -> dict:
    if value is None or value == "":
        return {}
    if not isinstance(value, dict):
        raise SchemaFileError(f"{where} must be a section, not {type(value).__name__}")
    if allowed is not None:
        unknown = sorted(str(k) for k in value if k not in allowed)
        if unknown:
            raise SchemaFileError(f"{where}: unknown key {', '.join(unknown)} (known: {', '.join(allowed)})")
    return value


def _bool(value: Any, where: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise SchemaFileError(f"{where} must be true or false")


def _int(value: Any, where: str) -> int:
    if isinstance(value, str) and readings.is_number(value):
        value = json.loads(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaFileError(f"{where} must be a whole number")
    return value


def _name(name: Any, where: str) -> str:
    text = str(name)
    # A dot would make the flat keys drift is compared by ambiguous (and no system. collection gets through).
    if not text or "." in text or "$" in text or "\0" in text:
        raise SchemaFileError(f"{where}: {text!r} is not a name: no dots, $ or empty names")
    return text


def _index(value: Any, where: str) -> Index:
    block = _mapping(value, where, ("keys", "unique", "sparse", "expire_after_seconds", "force"))
    keys = block.get("keys")
    if not isinstance(keys, list) or not keys:
        raise SchemaFileError(f"{where}.keys must be a list of {{field, order}}")
    out = []
    for i, entry in enumerate(keys):
        item = _mapping(entry, f"{where}.keys.{i}", ("field", "order"))
        order = _int(item.get("order"), f"{where}.keys.{i}.order")
        if order not in (1, -1) or not item.get("field"):
            raise SchemaFileError(f"{where}.keys.{i} needs a field, and an order of 1 or -1")
        out.append((str(item["field"]), order))
    expire = block.get("expire_after_seconds")
    return Index(
        keys=tuple(out),
        unique=_bool(block.get("unique", False), f"{where}.unique"),
        sparse=_bool(block.get("sparse", False), f"{where}.sparse"),
        expire_after_seconds=None if expire is None else _int(expire, f"{where}.expire_after_seconds"),
        force=_bool(block.get("force", False), f"{where}.force"),
    )


def _validator(value: Any, where: str) -> dict:
    block = _mapping(value, where, ("required", "properties"))
    required = block.get("required") or []
    if not isinstance(required, list) or not all(isinstance(f, str) for f in required):
        raise SchemaFileError(f"{where}.required must be a list of field names")
    properties = _mapping(block.get("properties"), f"{where}.properties")
    for name, rules in properties.items():
        _mapping(rules, f"{where}.properties.{name}")
    out: dict[str, Any] = {}
    if required:                       # MongoDB refuses an empty "required"
        out["required"] = list(required)
    if properties:
        out["properties"] = properties
    return out


def _no_javascript(value: Any, where: str) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in _JAVASCRIPT:
                raise SchemaFileError(f"{where}: {key} runs JavaScript on the server and is not allowed")
            _no_javascript(child, where)
    elif isinstance(value, list):
        for child in value:
            _no_javascript(child, where)


def _migration(name: str, value: Any) -> Migration:
    where = f"migrations.{name}"
    block = _mapping(value, where, ("collection", "filter", "update"))
    collection = _name(block.get("collection") or "", f"{where}.collection")
    if collection == HISTORY:
        raise SchemaFileError(f"{where}: {collection} is not a collection a file may change")
    if "filter" not in block:
        raise SchemaFileError(f"{where}.filter is required ({{}} for every document)")
    update = _mapping(block.get("update"), f"{where}.update", tuple(sorted(_OPERATORS)))
    if not update:
        raise SchemaFileError(f"{where}.update needs one of {', '.join(sorted(_OPERATORS))}")
    selection = _mapping(block.get("filter"), f"{where}.filter")
    _no_javascript([selection, update], where)
    return Migration(name, collection, selection, update)


def parse(data: Any) -> tuple[dict[str, Collection_], list[Migration]]:
    """(the collections, the migrations in the order they run) of a schema file. Raises SchemaFileError for anything
    the sink would have to guess about or leave out."""
    top = _mapping(data, "the file", ("collections", "migrations"))
    collections: dict[str, Collection_] = {}
    for name, value in _mapping(top.get("collections"), "collections").items():
        where = f"collections.{name}"
        name = _name(name, "collections")
        if name == HISTORY:
            raise SchemaFileError(f"{where}: {name} is not a collection a file may change")
        block = _mapping(value, where, ("indexes", "validator"))
        indexes = {}
        for index, spec in _mapping(block.get("indexes"), f"{where}.indexes").items():
            if str(index) == "_id_":
                raise SchemaFileError(f"{where}.indexes: _id_ is MongoDB's own index")
            indexes[_name(index, f"{where}.indexes")] = _index(spec, f"{where}.indexes.{index}")
        validator = _validator(block["validator"], f"{where}.validator") if "validator" in block else None
        collections[name] = Collection_(indexes, validator)
    migrations = _mapping(top.get("migrations"), "migrations")
    return collections, [_migration(str(name), migrations[name]) for name in sorted(migrations, key=str)]


# ── The database ──────────────────────────────────────────────────────────────

def _mongo_validator(validator: dict) -> dict:
    if not validator:
        return {}
    return {"$jsonSchema": {"bsonType": "object", **validator}}


def _file_validator(live: dict) -> dict:
    schema = (live or {}).get("$jsonSchema") or {}
    return {key: schema[key] for key in ("required", "properties") if schema.get(key)}


def _live_index(info: dict) -> Index:
    def order(value: Any) -> Any:
        return int(value) if isinstance(value, float) and value.is_integer() else value

    extra = tuple(sorted(k for k in ("partialFilterExpression", "collation", "hidden") if info.get(k)))
    expire = info.get("expireAfterSeconds")
    return Index(keys=tuple((field_, order(o)) for field_, o in info["key"]), unique=bool(info.get("unique")),
                 sparse=bool(info.get("sparse")), expire_after_seconds=None if expire is None else int(expire),
                 extra=extra)


def _validators(db: Any, names: Collection[str]) -> dict[str, dict]:
    """{collection: its validator} for those of *names* that exist."""
    if not names:
        return {}
    found = db.list_collections(filter={"name": {"$in": list(names)}})
    return {info["name"]: (info.get("options") or {}).get("validator") or {} for info in found}


def _live_indexes(collection: Any) -> dict[str, dict]:
    """{name: what index_information says} for every index but MongoDB's own."""
    return {name: info for name, info in collection.index_information().items() if name != "_id_"}


def _create(collection: Any, name: str, index: Index) -> None:
    options: dict[str, Any] = {"name": name}
    if index.unique:
        options["unique"] = True
    if index.sparse:
        options["sparse"] = True
    if index.expire_after_seconds is not None:
        options["expireAfterSeconds"] = index.expire_after_seconds
    collection.create_index(list(index.keys), **options)


def _set_validator(db: Any, name: str, validator: dict) -> None:
    db.command("collMod", name, validator=validator)


def _create_collection(db: Any, name: str, validator: dict) -> None:
    db.create_collection(name, **({"validator": validator} if validator else {}))


def _recreate(collection: Any, name: str, info: dict) -> None:
    """An index as it was, with every option it had."""
    options = {k: v for k, v in info.items() if k not in ("key", "v", "ns", "background")}
    collection.create_index(list(info["key"]), name=name, **options)


@dataclass
class _Step:
    what: str                                    # "create index users.email_1"
    do: Callable[[], Any]
    undo: Optional[Callable[[], Any]] = None


@dataclass
class _Plan:
    structure: list[_Step] = field(default_factory=list)      # collections, validators, indexes
    migrations: list[Migration] = field(default_factory=list)
    drops: list[_Step] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)         # why nothing may run
    reports: list[str] = field(default_factory=list)          # said, and left alone
    unchanged: int = 0

    def described(self) -> list[str]:
        return ([s.what for s in self.structure]
                + [f"run migration {m.id} on {m.collection}" for m in self.migrations]
                + [s.what for s in self.drops])


class MongoSchemaSink(BaseSink):
    """A database's collections, indexes and validators, and its data migrations."""

    object_name = "database"
    can_restore = True

    def __init__(self, *, settings: Any, rule_config: dict, tenant_id: str = "default", **_kwargs: Any) -> None:
        from app.pipeline.sinks.mongo import mongo_client

        self._settings  = settings
        self._rule      = rule_config or {}
        self._tenant_id = tenant_id
        self._client    = mongo_client(settings)
        self._can_transact: Optional[bool] = None
        # What this sync did to a file's structure, to take back if a later file fails: {(env, file): ...}.
        self._undo: dict[tuple[str, str], list[_Step]] = {}
        self._ran:  dict[tuple[str, str], list[str]] = {}

    def refuse_secrets(self, secret_fields: Collection[str], file_path: str) -> None:
        # A migration is recorded, and compared with Git, by its text.
        if secret_fields:
            raise SchemaFileError(f"{file_path}: a database schema file holds no @secret value "
                                  f"({', '.join(sorted(secret_fields))})")

    def _database(self, env: str):
        name = database_of(self._settings, self._rule, self._tenant_id, env)
        if name in _SYSTEM_DATABASES:
            raise SchemaSyncError(f"{name} is MongoDB's own database; a schema is not synced into it")
        return self._client[name]

    # ── What a sync would do ─────────────────────────────────────────────────

    def _build(self, db: Any, data: Any, file_path: str) -> _Plan:
        collections, migrations = parse(data)
        plan = _Plan()
        prune = extract_prune_config(self._rule)
        validators = _validators(db, list(collections))
        for name, wanted in collections.items():
            self._plan_collection(db, name, wanted, validators.get(name), prune, plan)
        self._plan_migrations(db, migrations, file_path, plan)
        return plan

    def _plan_collection(self, db: Any, name: str, wanted: Collection_, validator: Optional[dict], prune: Any,
                         plan: _Plan) -> None:
        collection = db[name]
        exists = validator is not None
        if not exists:
            new = _mongo_validator(wanted.validator or {})
            # A collection is never dropped; taking back means taking its validator off.
            undo = partial(_set_validator, db, name, {}) if new else None
            plan.structure.append(_Step(f"create collection {name}", partial(_create_collection, db, name, new), undo))
        elif wanted.validator is not None and validator != _mongo_validator(wanted.validator):
            plan.structure.append(_Step(
                f"change the validator of {name}",
                partial(_set_validator, db, name, _mongo_validator(wanted.validator)),
                partial(_set_validator, db, name, validator or {})))
        elif wanted.validator is not None:
            plan.unchanged += 1

        live = _live_indexes(collection) if exists else {}
        for index, spec in wanted.indexes.items():
            what = f"{name}.{index}"
            if index not in live:
                plan.structure.append(_Step(f"create index {what}", partial(_create, collection, index, spec),
                                            partial(collection.drop_index, index)))
                continue
            different = spec.differs_from(_live_index(live[index]))
            if not different:
                plan.unchanged += 1
            elif not spec.force:
                plan.problems.append(
                    f"index {what} differs from the database ({', '.join(different)}): rebuilding it can block writes, "
                    f"so it needs force: true on the index")
            else:
                plan.structure.append(self._rebuild(collection, index, spec, live[index], what))

        for index in sorted(set(live) - set(wanted.indexes)):
            what = f"{name}.{index}"
            protected = any(fnmatch.fnmatch(k, p) for p in prune.protection for k in (index, what))
            if prune.enabled and not protected:
                plan.drops.append(_Step(f"drop index {what}", partial(collection.drop_index, index),
                                        partial(_recreate, collection, index, live[index])))
            else:
                plan.reports.append(f"index {what} is in the database and not in the file")

    @staticmethod
    def _rebuild(collection: Any, index: str, spec: Index, info: dict, what: str) -> _Step:
        def rebuild() -> None:
            collection.drop_index(index)
            try:
                _create(collection, index, spec)
            except Exception:
                _recreate(collection, index, info)       # never left without the index it had
                raise

        def undo() -> None:
            collection.drop_index(index)
            _recreate(collection, index, info)

        return _Step(f"rebuild index {what} (force)", rebuild, undo)

    def _plan_migrations(self, db: Any, migrations: list[Migration], file_path: str, plan: _Plan) -> None:
        records = {r["_id"]: r for r in db[HISTORY].find({})}
        for migration in migrations:
            record = records.get(migration.id)
            if record is None:
                plan.migrations.append(migration)
            elif record.get("state") == "started":
                plan.problems.append(
                    f"migration {migration.id} was interrupted on a server with no transactions, and its $inc may have "
                    f"reached some documents: check the data, then set state: \"applied\" on its record in {HISTORY}, "
                    f"or delete the record to run it again")
            elif record.get("sha256") != migration.sha256:
                other = f" (by {record['file']})" if record.get("file") not in (None, file_path) else ""
                plan.problems.append(f"applied migration {migration.id} was edited{other}: an applied migration is "
                                     f"never run again, so write the change as a new one")
            else:
                plan.unchanged += 1
        here = {m.id for m in migrations}
        for name, record in sorted(records.items()):
            if record.get("file") == file_path and name not in here:
                plan.reports.append(f"migration {name} was removed from Git, and stays applied")

    def plan(self, data: Any, env: str, file_path: str) -> dict[str, Any]:
        """What a sync of the file would do, with nothing changed: the dry run."""
        planned = self._build(self._database(env), data, file_path)
        return {"plan": planned.described(), "problems": planned.problems, "reports": planned.reports,
                "unchanged": planned.unchanged}

    # ── Sync ─────────────────────────────────────────────────────────────────

    def _write(self, *, flat_data: dict[str, str], sync_mode: Any, datasource: str, env: str, repo: str,
               branch: str, commit_sha: str, file_path: str, labels: Any, total_sources: int,
               data: Any = None, source_text: str = "") -> dict[str, Any]:
        db = self._database(env)
        plan = self._build(db, data, file_path)
        if plan.problems:
            raise SchemaSyncError("; ".join(plan.problems))

        done: list[_Step] = []
        ran: list[str] = []
        record = {"file": file_path, "commit": commit_sha, "rule": f"{self._rule.get('platform')}/{datasource}"}
        try:
            for step in plan.structure:
                step.do()
                done.append(step)
            for migration in plan.migrations:
                self._run(db, migration, record)
                ran.append(migration.id)
            for step in plan.drops:
                step.do()
                done.append(step)
        except Exception as exc:
            undone = self._take_back(done)
            raise SchemaSyncError(self._failure(exc, plan, ran, undone)) from exc

        self._undo[(env, file_path)] = done
        self._ran[(env, file_path)] = ran
        said = plan.described() + plan.reports
        return {"written": len(done) + len(ran), "unchanged": plan.unchanged, "strategy": STRATEGY,
                "note": "; ".join(said)}

    @staticmethod
    def _failure(exc: Exception, plan: _Plan, ran: list[str], undone: list[str]) -> str:
        message = f"{exc}"
        if plan.migrations:
            message += f" (ran {len(ran)} of {len(plan.migrations)} migrations"
            message += f"; failed at {plan.migrations[len(ran)].id})" if len(ran) < len(plan.migrations) else ")"
        if undone:
            message += f"; taken back: {', '.join(undone)}"
        return message

    @staticmethod
    def _take_back(done: list[_Step]) -> list[str]:
        undone = []
        for step in reversed(done):
            if step.undo is None:
                continue
            try:
                step.undo()
                undone.append(step.what)
            except Exception:
                logger.exception("mongo schema: could not take back %r", step.what)
        return undone

    def _transactions(self) -> bool:
        if self._can_transact is None:
            hello = self._client.admin.command("hello")
            self._can_transact = bool(hello.get("setName") or hello.get("msg") == "isdbgrid")
        return self._can_transact

    def _run(self, db: Any, migration: Migration, about: dict) -> None:
        """Run one data migration so that running its sync again does it no second time."""
        import pymongo

        target, history = db[migration.collection], db[HISTORY]
        started = time.monotonic()
        record = {"_id": migration.id, "sha256": migration.sha256, "spec": migration.spec,
                  "collection": migration.collection, **about}

        def applied(result: Any) -> dict:
            return {**record, "state": "applied", "applied_at": datetime.now(timezone.utc),
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "matched": result.matched_count, "modified": result.modified_count}

        with pymongo.timeout(_MIGRATION_SECONDS):
            if migration.repeatable:
                # Safe to run twice, so it needs no transaction (which a server ends after a minute).
                history.insert_one(applied(target.update_many(migration.filter, migration.update)))
            elif self._transactions():
                def once(session: Any) -> None:
                    result = target.update_many(migration.filter, migration.update, session=session)
                    history.insert_one(applied(result), session=session)

                with self._client.start_session() as session:
                    session.with_transaction(once)
            else:
                history.insert_one({**record, "state": "started"})
                result = target.update_many(migration.filter, migration.update)
                history.replace_one({"_id": migration.id}, applied(result))
        logger.info("mongo schema: migration %s applied to %s", migration.id, migration.collection)

    # ── A later file of the same sync failed ─────────────────────────────────

    def snapshot_file_data(self, datasource: str, env: str, file_path: str) -> list:
        return []                       # what to take back is what _write did, which it keeps

    def restore_file_data(self, datasource: str, env: str, file_path: str, snapshot: list) -> None:
        self._take_back(self._undo.pop((env, file_path), []))
        ran = self._ran.pop((env, file_path), [])
        if ran:
            raise DataMigrationsAreNotUndone(f"{file_path}: {', '.join(ran)} stay applied")

    # ── Drift ────────────────────────────────────────────────────────────────

    def read_values(self, keys: Collection[str], datasource: str, env: str) -> dict[str, str]:
        """The keys of the file as the database has them now."""
        if not keys:
            return {}
        try:
            live = self._live_file(self._database(env), keys)
            flat = transformer._flatten(live)
            out: dict[str, str] = {}
            for key in keys:
                if key.startswith("collections.") and ".indexes." in key and key.endswith(".force"):
                    out[key] = UNREADABLE          # the file's word on a rebuild, not something a database has
                elif key in flat:
                    out[key] = flat[key]
            return out
        except Exception as exc:
            return self._read_failed(exc, "MongoSchemaSink.read_values")

    @staticmethod
    def _live_file(db: Any, keys: Collection[str]) -> dict:
        """The part of the database *keys* speak of, in the file's shape."""
        names = {parts[1] for parts in (k.split(".") for k in keys) if parts[0] == "collections" and len(parts) > 1}
        validators = _validators(db, names)
        collections: dict[str, Any] = {}
        for name, validator in validators.items():
            indexes = {}
            for index, info in _live_indexes(db[name]).items():
                spec = _live_index(info)
                indexes[index] = {
                    "keys": [{"field": f, "order": o} for f, o in spec.keys],
                    "unique": spec.unique, "sparse": spec.sparse,
                    **({} if spec.expire_after_seconds is None
                       else {"expire_after_seconds": spec.expire_after_seconds}),
                }
            collections[name] = {"indexes": indexes, "validator": _file_validator(validator)}
        migrations = {r["_id"]: json.loads(r["spec"]) for r in db[HISTORY].find({}) if r.get("state") == "applied"}
        return {"collections": collections, "migrations": migrations}

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

"""
app/pipeline/sinks/mongo_schema.py
──────────────────────────────────
MongoDB with ``update_strategy: STRATEGY_SCHEMA``: the file says which indexes and validators a database has, and
which changes to its data run once.

    collections:
      users:
        indexes:
          email_1: {keys: [{field: email, order: 1}], unique: true}
        schema: db/users.cue            # a CUE schema of one document, in the schema repository
        validation_action: warn         # or error, MongoDB's default
    migrations:
      "0001_backfill_phone":
        collection: users
        filter: {phone: {$exists: false}}
        update: {$set: {phone: null}}

The rule's destination_template names the **database** (else the datasource's ``database``).

A collection's ``schema`` is the CUE schema of one of its documents, in the tenant's schema repository (the language that
checks every file). ``vartrack-bundle mongo-validator`` turns it into the $jsonSchema MongoDB installs, and a sync counts
the documents already there that the new validator would fail (it never blocks on the count).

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
import subprocess
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Any, Optional

from app import errors
from app.pipeline import readings, schema_paths, transformer
from app.pipeline.sinks.base import UNREADABLE, BaseSink
from app.pipeline.sinks.key_formatter import resolve_destination
from app.tasks.payload import extract_prune_config

logger = logging.getLogger(__name__)

HISTORY = "_vartrack_migrations"
DEFAULT_LARGE_COLLECTION_DOCUMENTS = 100_000
STRATEGY = "STRATEGY_SCHEMA"

_SYSTEM_DATABASES = ("admin", "config", "local")
_REPEATABLE = frozenset({"$set", "$unset", "$rename"})       # running one of these twice leaves what one run leaves
_OPERATORS = _REPEATABLE | {"$inc"}
_JAVASCRIPT = ("$where", "$function", "$accumulator")        # operators that run JavaScript on the server
# Below Celery's soft limit, so the server stops a statement before the worker is stopped waiting for it.
_MIGRATION_SECONDS = 240
_COUNT_MILLISECONDS = 10_000                                 # a count of the documents a validator would fail
_ACTIONS = ("warn", "error")
_DEFAULT_ACTION = "error"                                    # MongoDB's own default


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
    schema: Optional[str] = None         # None: the file says nothing about a validator, and it is left as it is
    validation_action: Optional[str] = None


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


def _schema_path(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise SchemaFileError(f"{where} must be a path to a CUE schema in the schema repository")
    if value == schema_paths.NONE or (why := schema_paths.schema_problem(value)):
        raise SchemaFileError(f"{where} {value!r} {why if value != schema_paths.NONE else 'must name a schema'}")
    return value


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
        block = _mapping(value, where, ("indexes", "schema", "validation_action"))
        indexes = {}
        for index, spec in _mapping(block.get("indexes"), f"{where}.indexes").items():
            if str(index) == "_id_":
                raise SchemaFileError(f"{where}.indexes: _id_ is MongoDB's own index")
            indexes[_name(index, f"{where}.indexes")] = _index(spec, f"{where}.indexes.{index}")
        schema = _schema_path(block["schema"], f"{where}.schema") if "schema" in block else None
        action = block.get("validation_action")
        if action is not None and action not in _ACTIONS:
            raise SchemaFileError(f"{where}.validation_action must be warn or error")
        if action is not None and schema is None:
            raise SchemaFileError(f"{where}.validation_action needs a schema")
        collections[name] = Collection_(indexes, schema, action)
    migrations = _mapping(top.get("migrations"), "migrations")
    return collections, [_migration(str(name), migrations[name]) for name in sorted(migrations, key=str)]


# ── The database ──────────────────────────────────────────────────────────────

def _installed(validator: dict, schema: str) -> dict:
    """What collMod gets: the converted $jsonSchema, titled with the path it came from, so that what the database
    holds says which file it is."""
    return {"$jsonSchema": {**validator, "title": schema}}


def _path_of(live: Optional[dict]) -> str:
    """The schema path an installed validator carries, "" for one varTrack did not install."""
    title = ((live or {}).get("$jsonSchema") or {}).get("title")
    return title if isinstance(title, str) else ""


def _utc(value: Any) -> datetime:
    """A time out of the history as a time with a zone: the driver hands back one without."""
    if not isinstance(value, datetime):
        return datetime.min.replace(tzinfo=timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _about(count: int) -> str:
    """3_100_000 as 3.1M, 41_200 as 41,200."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M".replace(".0M", "M")
    return f"{count:,}"


def _repeats_pipeline(fields: list[str], sparse: bool) -> list[dict]:
    """The aggregate that counts the values a unique index on *fields* would meet twice: {values, documents, missing}.
    A document holds a value once however many times its array repeats it, and a missing field reads as null, as in the
    index; a sparse index leaves out a document that has none of its fields.

    Each array is made a set inside its own document before it is unwound, so one document gives one row per value and
    one group counts the documents; grouping by (value, document) first would hold every row of the collection in
    memory twice."""
    names = [f"k{i}" for i in range(len(fields))]
    pipeline: list[dict] = []
    if sparse:
        pipeline.append({"$match": {"$or": [{field_: {"$exists": True}} for field_ in fields]}})
    pipeline.append({"$project": {name: {"$cond": [{"$isArray": f"${field_}"}, {"$setUnion": [f"${field_}", []]}, f"${field_}"]}
                                  for name, field_ in zip(names, fields)}})
    for name in names:
        pipeline.append({"$unwind": {"path": f"${name}", "preserveNullAndEmptyArrays": True}})
    pipeline += [
        {"$group": {"_id": {name: {"$ifNull": [f"${name}", None]} for name in names}, "n": {"$sum": 1}}},
        {"$match": {"n": {"$gt": 1}}},
        {"$group": {"_id": None, "values": {"$sum": 1}, "documents": {"$sum": "$n"},
                    "missing": {"$sum": {"$cond": [{"$and": [{"$eq": [f"$_id.{name}", None]} for name in names]}, 1, 0]}}}},
    ]
    return pipeline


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
    return {name: found[0] for name, found in _collections(db, names).items()}


def _collections(db: Any, names: Collection[str]) -> dict[str, tuple[dict, str]]:
    """{collection: (its validator, its validationAction)} for those of *names* that exist."""
    if not names:
        return {}
    found = db.list_collections(filter={"name": {"$in": list(names)}})
    out = {}
    for info in found:
        options = info.get("options") or {}
        out[info["name"]] = (options.get("validator") or {}, options.get("validationAction") or _DEFAULT_ACTION)
    return out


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


def _set_validator(db: Any, name: str, validator: dict, action: str = _DEFAULT_ACTION) -> None:
    db.command("collMod", name, validator=validator, validationAction=action)


def _create_collection(db: Any, name: str, validator: dict, action: str = _DEFAULT_ACTION) -> None:
    db.create_collection(name, **({"validator": validator, "validationAction": action} if validator else {}))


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
    weigh: list[tuple[str, str, str]] = field(default_factory=list)   # (collection, the step, what it does to it)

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
        self._others: list[Any] = []                 # the sinks of other rules this one read, to close
        self._converted: dict[str, dict] = {}        # {schema path: the $jsonSchema it converts to}
        # What this sync did to a file's structure, to take back if a later file fails: {(env, file): ...}.
        self._undo: dict[tuple[str, str], list[_Step]] = {}
        self._ran:  dict[tuple[str, str], list[str]] = {}

    def refuse_secrets(self, secret_fields: Collection[str], file_path: str) -> None:
        # A migration is recorded, and compared with Git, by its text.
        if secret_fields:
            raise SchemaFileError(f"{file_path}: a database schema file holds no @secret value "
                                  f"({', '.join(sorted(secret_fields))})")

    def _validator_of(self, schema: str) -> dict:
        """The validator the CUE schema at *schema* converts to, read from the schema repository as this process
        holds it (the clone the file was just checked against)."""
        if schema not in self._converted:
            self._converted[schema] = self._convert(schema)
        return _installed(self._converted[schema], schema)

    def _convert(self, schema: str) -> dict:
        from app.config import _bundle_binary
        from app.schema_registry.manager import get_schema_manager

        root = get_schema_manager().tenant_schema_root(self._tenant_id)
        try:
            file = schema_paths.join_inside(root, schema)
        except ValueError as exc:
            raise SchemaFileError(str(exc)) from exc
        if not file.is_file():
            raise SchemaFileError(f"{schema} is not in the schema repository of tenant {self._tenant_id}")
        binary = _bundle_binary()
        if not binary:
            raise SchemaSyncError("vartrack-bundle is not installed: it turns a collection's schema into a validator")
        try:
            run = subprocess.run([binary, "mongo-validator", schema], capture_output=True, text=True, timeout=30,
                                 cwd=str(root.resolve()))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SchemaSyncError(errors.public(
                exc, doing=f"read {schema} with vartrack-bundle", store="vartrack-bundle")) from exc
        if run.returncode != 0:
            raise SchemaFileError(run.stderr.strip() or f"{schema} cannot be a MongoDB validator")
        try:
            converted = json.loads(run.stdout)
        except json.JSONDecodeError as exc:
            raise SchemaSyncError(f"vartrack-bundle printed invalid JSON for {schema}: {exc}") from exc
        if not isinstance(converted, dict):
            raise SchemaSyncError(f"vartrack-bundle printed no validator for {schema}")
        return converted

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
        states = _collections(db, list(collections))
        for name, wanted in collections.items():
            self._plan_collection(db, name, wanted, states.get(name), prune, plan)
        self._plan_migrations(db, migrations, file_path, plan)
        for migration in plan.migrations:
            plan.weigh.append((migration.collection, f"migration {migration.id}",
                               "one updateMany over every document that matches, within 240 s"))
        plan.reports.extend(self._size_warnings(db, plan))
        return plan

    def _size_warnings(self, db: Any, plan: _Plan) -> list[str]:
        """What a step does to a collection that holds many documents here. Only said, never a stop."""
        settings = self._settings
        threshold = int(settings.get("large_collection_documents") or DEFAULT_LARGE_COLLECTION_DOCUMENTS)
        sizes: dict[str, Optional[int]] = {}
        said = []
        for collection, step, what in plan.weigh:
            if collection not in sizes:
                try:
                    sizes[collection] = db[collection].estimated_document_count()
                except Exception:
                    sizes[collection] = None             # a warning is never a reason to fail
            total = sizes[collection]
            if total is not None and total >= threshold:
                said.append(f"{step}: {what}: {collection} has about {_about(total)} documents here")
        return said

    def _plan_collection(self, db: Any, name: str, wanted: Collection_, live_state: Optional[tuple[dict, str]],
                         prune: Any, plan: _Plan) -> None:
        collection = db[name]
        exists = live_state is not None
        validator, action = live_state if live_state is not None else ({}, _DEFAULT_ACTION)
        if wanted.schema is None:
            new, new_action = {}, _DEFAULT_ACTION
        else:
            try:
                new, new_action = self._validator_of(wanted.schema), wanted.validation_action or _DEFAULT_ACTION
            except SchemaFileError as exc:
                plan.problems.append(f"collection {name}: {exc}")
                new, new_action = {}, _DEFAULT_ACTION
        if not exists:
            # A collection is never dropped; taking back means taking its validator off.
            undo = partial(_set_validator, db, name, {}) if new else None
            plan.structure.append(_Step(f"create collection {name}" + (f" from {wanted.schema}" if new else ""),
                                        partial(_create_collection, db, name, new, new_action), undo))
        elif wanted.schema is not None and (validator != new or action != new_action):
            plan.structure.append(_Step(
                f"change the validator of {name} from {wanted.schema}{self._failing(collection, new)}",
                partial(_set_validator, db, name, new, new_action),
                partial(_set_validator, db, name, validator or {}, action)))
        elif wanted.schema is not None:
            plan.unchanged += 1

        live = _live_indexes(collection) if exists else {}
        for index, spec in wanted.indexes.items():
            what = f"{name}.{index}"
            if index not in live:
                same = [other for other, info in sorted(live.items())
                        if other not in wanted.indexes and _live_index(info).keys == spec.keys]
                if same:
                    # MongoDB would refuse the create ("Index already exists with a different name"), after the rest
                    # of the file was planned: say it now, with the name to use.
                    plan.problems.append(f"{name} already has these keys as {same[0]}: use that name in the file")
                    continue
                said, repeated = (self._repeats(collection, spec, {}) if spec.unique and exists else ("", None))
                if repeated:
                    plan.problems.append(self._repeat_problem(name, index, repeated))
                    continue
                plan.structure.append(_Step(f"create index {what}{said}", partial(_create, collection, index, spec),
                                            partial(collection.drop_index, index)))
                if getattr(spec, "unique", False) and exists:
                    plan.weigh.append((name, f"create index {what}",
                                       "it is unique, and fails part way if the documents there repeat a value"))
                continue
            different = spec.differs_from(_live_index(live[index]))
            if not different:
                plan.unchanged += 1
            elif not spec.force:
                plan.problems.append(
                    f"index {what} differs from the database ({', '.join(different)}): rebuilding it can block writes, "
                    f"so it needs force: true on the index")
            else:
                said, repeated = (self._repeats(collection, spec, live[index])
                                  if spec.unique and "unique" in different else ("", None))
                if repeated:
                    plan.problems.append(self._repeat_problem(name, index, repeated))
                    continue
                step = self._rebuild(collection, index, spec, live[index], what)
                step.what += said
                plan.structure.append(step)
                plan.weigh.append((name, f"rebuild index {what} (force)",
                                   "the index is dropped first, so queries that used it scan the collection until the "
                                   "new one is built"))

        for index in sorted(set(live) - set(wanted.indexes)):
            what = f"{name}.{index}"
            protected = any(fnmatch.fnmatch(k, p) for p in prune.protection for k in (index, what))
            if prune.enabled and not protected:
                plan.drops.append(_Step(f"drop index {what}", partial(collection.drop_index, index),
                                        partial(_recreate, collection, index, live[index])))
            else:
                plan.reports.append(f"index {what} is in the database and not in the file")

    @staticmethod
    def _failing(collection: Any, validator: dict) -> str:
        """": 1,204 of about 3.1M documents fail it", for a validator about to be installed on documents already
        there. Never an error, and never more than a count: it only says what the change would meet."""
        schema = validator.get("$jsonSchema")
        if not schema:
            return ""
        try:
            total = collection.estimated_document_count()
            if not total:
                return ""
            failing = collection.count_documents({"$nor": [{"$jsonSchema": schema}]}, maxTimeMS=_COUNT_MILLISECONDS)
        except Exception as exc:
            logger.info("mongo schema: the documents that fail a validator were not counted: %s", exc)
            return f": could not count in {_COUNT_MILLISECONDS // 1000} s"
        return f": {failing:,} of about {_about(total)} documents fail it"

    @staticmethod
    def _repeat_problem(collection: str, index: str, repeated: str) -> str:
        return (f"collection {collection}: index {index} is unique, and {repeated}: remove the repeats, or drop unique "
                f"from the index")

    @staticmethod
    def _repeats(collection: Any, spec: Index, live: dict) -> tuple[str, Optional[str]]:
        """(what to add to the step, the repeats it would meet) for a unique index about to be made on documents already
        there. Counts, never values: a repeated value may be somebody's phone number. Never an error, and a count that
        cannot be had only says so: MongoDB still refuses a repeat when it makes the index."""
        if live.get("collation"):
            return ": not counted (the index has a collation)", None
        fields = [field_ for field_, _order in spec.keys]
        try:
            if not collection.estimated_document_count():
                return "", None
            found = list(collection.aggregate(_repeats_pipeline(fields, spec.sparse),
                                              maxTimeMS=_COUNT_MILLISECONDS, allowDiskUse=True))
        except Exception as exc:
            logger.info("mongo schema: the repeats under a unique index were not counted: %s", exc)
            return f": could not count the repeats in {_COUNT_MILLISECONDS // 1000} s", None
        if not found or not found[0].get("values"):
            return ": no value repeats", None
        values, documents = int(found[0]["values"]), int(found[0]["documents"])
        text = (f"{values:,} value{'s' if values != 1 else ''} repeat{'' if values != 1 else 's'}, "
                f"in {documents:,} documents")
        if found[0].get("missing"):
            text += f" (one of them is a missing {'/'.join(fields)})"
        return "", text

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

    def _waiting(self, plan: _Plan, env: str) -> str:
        """Why this sync holds back: a data migration it would run that the environment named by the rule's `after` has
        not applied yet, or has with other text. Indexes and validators are state, so they are not waited for. "" when
        nothing holds it."""
        after = (self._rule.get("after") or {}).get(env)
        if not after or not plan.migrations:
            return ""
        from app.pipeline import schema_rules
        from app.pipeline.sinks import create_sink

        try:
            other_rule = schema_rules.waited_for(self._rule, self._tenant_id, after)
        except ValueError as exc:
            raise SchemaSyncError(str(exc)) from exc
        if other_rule is None:
            theirs = self._database(after)
        else:
            other = create_sink(datasource=other_rule["datasource"], rule_config=other_rule, tenant_id=self._tenant_id)
            if not isinstance(other, MongoSchemaSink):
                raise SchemaSyncError(f"after names {after}, which is not a MongoDB database")
            self._others.append(other)
            theirs = other._database(after)
        records = {r["_id"]: r for r in theirs[HISTORY].find({})}
        lacks = []
        for migration in plan.migrations:
            held = records.get(migration.id)
            if held is None or held.get("state") != "applied":
                lacks.append(f"migration {migration.id} is not applied there yet")
            elif held.get("sha256") != migration.sha256:
                lacks.append(f"migration {migration.id} is not the same there")
        if not lacks:
            return ""
        more = f" and {len(lacks) - 3} more" if len(lacks) > 3 else ""
        return f"waiting for {after}: {'; '.join(lacks[:3])}{more}"

    def plan(self, data: Any, env: str, file_path: str) -> dict[str, Any]:
        """What a sync of the file would do, with nothing changed: the dry run."""
        planned = self._build(self._database(env), data, file_path)
        waiting = self._waiting(planned, env) if not planned.problems else ""
        return {"plan": planned.described() + ([waiting] if waiting else []), "problems": planned.problems,
                "reports": planned.reports, "unchanged": planned.unchanged, **({"waiting": waiting} if waiting else {})}

    # ── Sync ─────────────────────────────────────────────────────────────────

    def _write(self, *, flat_data: dict[str, str], sync_mode: Any, datasource: str, env: str, repo: str,
               branch: str, commit_sha: str, file_path: str, labels: Any, total_sources: int,
               data: Any = None, source_text: str = "") -> dict[str, Any]:
        db = self._database(env)
        plan = self._build(db, data, file_path)
        if plan.problems:
            raise SchemaSyncError("; ".join(plan.problems))
        waiting = self._waiting(plan, env)
        if waiting:
            return {"written": 0, "unchanged": plan.unchanged, "strategy": STRATEGY, "waiting": waiting,
                    "note": "; ".join([waiting, *plan.reports])}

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
        message = errors.public(exc, doing="run the migration", store="mongo")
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

    def unmanaged(self, env: str, keys: Collection[str] = ()) -> list[tuple[str, str]]:
        """The indexes of the collections the file names that it does not: (collection.index, why)."""
        wanted: dict[str, set[str]] = {}
        for parts in (k.split(".") for k in keys):
            if parts[0] == "collections" and len(parts) > 1:
                wanted.setdefault(parts[1], set())
                if len(parts) > 3 and parts[2] == "indexes":
                    wanted[parts[1]].add(parts[3])
        if not wanted:
            return []
        db = self._database(env)
        found: list[tuple[str, str]] = []
        for name in sorted(_collections(db, list(wanted))):
            for index in sorted(set(_live_indexes(db[name])) - wanted[name]):
                found.append((f"{name}.{index}", "index is in the database and not in the file"))
        return found

    def history(self, env: str, limit: int = 200) -> dict[str, Any]:
        """The data migrations of the database of *env*, newest first (BaseSink.history). One that started and was
        never finished, which a standalone server can leave, comes first."""
        db = self._database(env)
        found = list(db[HISTORY].find({}))
        found.sort(key=lambda r: (r.get("applied_at") is None, _utc(r.get("applied_at")), str(r["_id"])), reverse=True)
        rows = []
        for record in found[:limit]:
            applied = record.get("applied_at")
            rows.append({
                "id": record["_id"], "kind": "data migration", "label": record["_id"],
                "how": "ran" if record.get("state") == "applied" else "started",
                "commit": str(record.get("commit") or ""),
                "appliedAt": _utc(applied).isoformat().replace("+00:00", "Z") if applied else "",
                "tookMs": int(record.get("duration_ms") or 0), "file": str(record.get("file") or ""),
                "sha256": str(record.get("sha256") or ""), "collection": str(record.get("collection") or ""),
                "matched": record.get("matched"), "modified": record.get("modified"),
            })
        return {"rows": rows, "total": len(found), "shape": None}

    def contents(self, env: str) -> dict[str, str]:
        """The applied data migrations, and each collection's validator and indexes, of the database of *env*."""
        db = self._database(env)
        out: dict[str, str] = {}
        for record in db[HISTORY].find({}):
            if record.get("state") == "applied":
                out[f"migration {record['_id']}"] = f"sha256 {str(record.get('sha256') or '')[:12]}"
        for info in db.list_collections():
            name = info["name"]
            if name == HISTORY or name.startswith("system."):
                continue
            options = info.get("options") or {}
            out[f"collection {name}"] = ""
            if validator := options.get("validator"):
                action = options.get("validationAction") or _DEFAULT_ACTION
                out[f"validator {name}"] = f"{_path_of(validator) or 'not installed by varTrack'}, {action}"
            for index, live in _live_indexes(db[name]).items():
                spec = _live_index(live)
                said = " ".join(f"{field_}:{order}" for field_, order in spec.keys)
                said += "".join(f" {flag}" for flag, on in (("unique", spec.unique), ("sparse", spec.sparse)) if on)
                if spec.expire_after_seconds is not None:
                    said += f" expires after {spec.expire_after_seconds}s"
                out[f"index {name}.{index}"] = said
        return out

    def _matches(self, validator: dict, schema: str) -> bool:
        """Whether *validator* is what the schema at *schema* converts to now."""
        try:
            return self._validator_of(schema) == validator
        except Exception:
            return False

    def _live_file(self, db: Any, keys: Collection[str]) -> dict:
        """The part of the database *keys* speak of, in the file's shape."""
        names = {parts[1] for parts in (k.split(".") for k in keys) if parts[0] == "collections" and len(parts) > 1}
        collections: dict[str, Any] = {}
        for name, (validator, action) in _collections(db, names).items():
            indexes = {}
            for index, info in _live_indexes(db[name]).items():
                spec = _live_index(info)
                indexes[index] = {
                    "keys": [{"field": f, "order": o} for f, o in spec.keys],
                    "unique": spec.unique, "sparse": spec.sparse,
                    **({} if spec.expire_after_seconds is None
                       else {"expire_after_seconds": spec.expire_after_seconds}),
                }
            collections[name] = {"indexes": indexes}
            if path := _path_of(validator):
                # What the database holds says which file it came from; a validator that is no longer what that file
                # converts to (the schema changed, or someone ran collMod) reads as a different value.
                collections[name]["schema"] = path if self._matches(validator, path) else \
                    f"{path} (the validator installed differs from it)"
                collections[name]["validation_action"] = action
        migrations = {r["_id"]: json.loads(r["spec"]) for r in db[HISTORY].find({}) if r.get("state") == "applied"}
        return {"collections": collections, "migrations": migrations}

    def close(self) -> None:
        for other in self._others:
            other.close()
        try:
            self._client.close()
        except Exception:
            pass

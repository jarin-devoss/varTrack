"""
app/pipeline/sinks/sql.py
─────────────────────────
Config values in a SQL database (Postgres or MySQL): a row for each key, or a row for each file, in one table.

    STRATEGY_KEY_VALUE (the default): a row for each key
        _vt_tenant  _vt_datasource  _vt_env      key              value
        acme        sql-config      production   database.host    db.prod.internal

    STRATEGY_FILE: a row for each file, holding the shape the file parsed to (`data`, json) and the file itself
    (`content`, in its own format, or the one file_format names)

The columns are the document fields MongoDB keeps, with the same names (`_vt_*`). A row is found by `_vt_id`, the sha256
of its identity, so that one primary key serves both shapes and stays short on MySQL.

One write, one step
───────────────────
Like the git sink, this sink keeps what a sync gives it (deferred_commit) and writes it in commit(env): one database
transaction for an environment, holding every file, the stale keys and the files let go. A failed sync leaves the table
exactly as it was, so there is nothing to snapshot or to put back.

A row that already holds the value is never written again, in any mode but an explicit GIT_UPSERT_ALL: a write fires the
table's triggers, moves `_vt_updated_at` and sends the change signal. The sink reads before it writes, on both engines.

The structure of a database (STRATEGY_SCHEMA) is another sink: sql_schema.py.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Optional

from app.parsers import formats
from app.pipeline.sinks.base import BaseSink, Plan, strategy_of
from app.pipeline.sinks.file_output import file_output
from app.pipeline.sinks.key_formatter import (
    SINK_DEFAULT_FORMAT, format_keys, key_format_from_str, resolve_destination, validate_sink_format,
)
from app.pipeline.sinks.labels import VarTrackLabels
from app.pipeline.sinks.sql_schema import (
    _ENGINES, _IDENTIFIER, SqlBusy, SqlSyncError, SqlUnreachable, _Engine, _MySql, _Postgres,
)
from app.pipeline.transformer import _flatten
from app.utils.enums.sync_mode import SyncMode

logger = logging.getLogger(__name__)

DEFAULT_TABLE = "vartrack_config"
KEY_VALUE, FILE = "STRATEGY_KEY_VALUE", "STRATEGY_FILE"
_BATCH = 1000                                  # rows in one statement
_SINK_KIND = "sql"

# The columns of a varTrack table, in the order a row is written. `data` is json, the rest is text.
_COLUMNS = ("_vt_id", "_vt_tenant", "_vt_datasource", "_vt_env", "key", "value", "data", "content", "format",
            "_vt_file", "_vt_managed_by", "_vt_repo", "_vt_branch", "_vt_commit")
# What says a row holds something else than the file wants: any of these differs, and the row is written.
_CONTENT = ("value", "data", "content", "format")


def table_of(settings: Any, rule_config: dict, tenant_id: str, env: str) -> str:
    """The table a sync of *env* writes: destination_template, else the datasource's table. Raises ValueError for a name
    that is not a plain identifier."""
    template = str(rule_config.get("destination_template") or "")
    if not template:
        return str(settings.get("table") or DEFAULT_TABLE)
    # An environment is a branch's name (release/1.0): what is not a letter, a digit or _ becomes _.
    safe = {"tenant": re.sub(r"[^A-Za-z0-9_]", "_", tenant_id), "env": re.sub(r"[^A-Za-z0-9_]", "_", env)}
    try:
        name = resolve_destination(template, **safe)
    except (KeyError, IndexError, ValueError):
        raise ValueError(f"destination_template {template!r} may use {{env}} and {{tenant}} only") from None
    if not _IDENTIFIER.match(name):
        raise ValueError(f"destination_template {template!r} gives {name!r} for {env!r}, which is not a table name "
                         f"(letters, digits and _, at most 63)")
    return name


def row_id(*parts: str) -> str:
    """The sha256, in hex, of a row's identity: each part length-prefixed, so no two identities join to the same text."""
    digest = hashlib.sha256()
    for part in parts:
        raw = part.encode("utf-8")
        digest.update(len(raw).to_bytes(4, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _canonical(value: Any) -> str:
    """A file's data as text that tells True from 1, and keeps the order of nothing."""
    return json.dumps(value, sort_keys=True, default=str)


def _is_schema_file(data: Any) -> bool:
    """A file of migrations: what a STRATEGY_SCHEMA datasource is given, never a config."""
    migrations = data.get("migrations") if isinstance(data, dict) else None
    return (isinstance(migrations, dict) and bool(migrations)
            and all(isinstance(m, dict) and isinstance(m.get("sql"), str) for m in migrations.values()))


@dataclass
class _Staged:
    """What a sync has to write to one table of one environment, kept until commit."""
    table: str
    rows: dict[str, tuple] = field(default_factory=dict)         # {_vt_id: the row, in _COLUMNS order}
    deletes: set[str] = field(default_factory=set)
    commit: str = ""
    tenant: str = ""
    datasource: str = ""
    force: bool = False          # GIT_UPSERT_ALL: rows are written even when they hold the same


class SqlSink(BaseSink):
    """Config values as rows."""

    object_name = "row"
    deferred_commit = True
    can_restore = False                  # nothing is written before commit(): there is nothing to put back

    def __init__(self, *, settings: Any, rule_config: dict | None = None, tenant_id: str = "default",
                 **_kwargs: Any) -> None:
        engine = str(settings.get("engine") or "")
        if engine not in _ENGINES:
            raise ValueError(f"sql datasource {settings.name}: engine must be postgres or mysql")
        rule = rule_config or {}
        strategy = strategy_of(rule)
        if strategy not in ("STRATEGY_UNSPECIFIED", KEY_VALUE, FILE):
            raise ValueError(f"sql datasource {settings.name}: this sink stores a row per key or a row per file; "
                             f"the rule's update_strategy is {KEY_VALUE} or {FILE} (a database's structure is STRATEGY_SCHEMA)")
        table = str(settings.get("table") or DEFAULT_TABLE)
        if not _IDENTIFIER.match(table):
            raise ValueError(f"sql datasource {settings.name}: table must be a plain table name")
        channel = str(settings.get("notify_channel") or "")
        if channel and (engine != "postgres" or not _IDENTIFIER.match(channel)):
            raise ValueError(f"sql datasource {settings.name}: notify_channel is a plain name, and for Postgres only")
        self._key_format = key_format_from_str(rule.get("key_format") or SINK_DEFAULT_FORMAT[_SINK_KIND].value)
        validate_sink_format(_SINK_KIND, self._key_format)
        self._settings = settings
        self._rule = rule
        self._tenant_id = tenant_id
        self._strategy = FILE if strategy == FILE else KEY_VALUE
        self._file_format = rule.get("file_format") or None
        self._xml_root = rule.get("xml_root_tag") or "config"
        self._channel = channel
        self._engine_class = _Postgres if engine == "postgres" else _MySql
        self._db: Optional[_Engine] = None
        self._ready: set[str] = set()                        # the tables known to be varTrack's
        self._staged: dict[str, _Staged] = {}                # {env: what its sync keeps for commit}
        self._sessioned: Any = None
        self.notes: dict[str, str] = {}                      # {env: said in the result of every file of its sync}

    # ── What a rule's strategy says, without a connection ────────────────────

    @classmethod
    def _strategy_of(cls, rule_config: dict | None) -> str:
        try:
            name = strategy_of(rule_config)
        except ValueError:
            return ""
        return KEY_VALUE if name in ("STRATEGY_UNSPECIFIED", KEY_VALUE) else name

    @classmethod
    def prunes_keys(cls, settings: Any, rule_config: dict) -> bool:
        return cls._strategy_of(rule_config) == KEY_VALUE

    @classmethod
    def prunes_files(cls, settings: Any, rule_config: dict) -> bool:
        return cls._strategy_of(rule_config) == FILE

    @classmethod
    def compares_first(cls, settings: Any, rule_config: dict) -> bool:
        # A row that already holds the value is not written again: the sink reads before it writes, at any size.
        return cls._strategy_of(rule_config) in (KEY_VALUE, FILE)

    @classmethod
    def key_space(cls, settings: Any, rule_config: dict, tenant_id: str, env: str) -> str:
        # Rows are found by tenant, rule and env: environments never share keys, even in one table, and nor do two
        # rules on one datasource (a row's identity carries the rule's name).
        from app.pipeline.rule_layers import rule_name
        server = rule_config.get("datasource") or settings.name
        return f"{tenant_id}/{server}/{rule_name(rule_config) or server}/{env}"

    @classmethod
    def store(cls, settings: Any, rule_config: dict) -> str:
        table = rule_config.get("destination_template") or settings.get("table") or DEFAULT_TABLE
        return cls._store_of(settings.get("engine"), settings.get("host"), settings.get("port"),
                             settings.get("database"), table)

    # ── The connection, and the table ────────────────────────────────────────

    def _open(self) -> _Engine:
        if self._db is None:
            self._db = self._engine_class(self._settings, str(self._settings.get("database") or ""))
        self._db.connect()
        if self._sessioned is not self._db.conn:             # the timeouts, once for each connection
            self._db.session()
            if self._db.name == "mysql":                     # the stamps are read back as UTC
                self._db.execute("SET SESSION time_zone = '+00:00'")
            self._sessioned = self._db.conn
        return self._db

    def _table(self, env: str) -> str:
        try:
            return table_of(self._settings, self._rule, self._tenant_id, env)
        except ValueError as exc:
            raise SqlSyncError(str(exc)) from exc

    @staticmethod
    def _qualified(db: _Engine, table: str) -> str:
        if db.name == "postgres":
            return '"%s"."%s"' % (db.schema.replace('"', '""'), table)          # type: ignore[attr-defined]
        return "`%s`.`%s`" % (db.database.replace("`", "``"), table)

    @staticmethod
    def _q(db: _Engine, column: str) -> str:
        return f'"{column}"' if db.name == "postgres" else f"`{column}`"

    def _fail(self, db: _Engine, exc: Exception, started: float) -> Exception:
        """The exception a failed statement is raised as: what a later try can pass (busy, unreachable) or not."""
        kind, said = db.failure(exc, time.monotonic() - started)
        return kind(said)

    def _has_table(self, db: _Engine, table: str) -> bool:
        if db.name == "postgres":
            return bool(db.rows("SELECT 1 FROM pg_tables WHERE schemaname = %s AND tablename = %s",
                                (db.schema, table)))                              # type: ignore[attr-defined]
        return bool(db.rows("SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
                            (db.database, table)))

    def _ddl(self, db: _Engine, table: str) -> list[str]:
        name = self._qualified(db, table)
        if db.name == "postgres":
            index = f"{table}_vt_env" if len(table) < 55 else "vt_" + hashlib.sha256(table.encode()).hexdigest()[:20]
            return [
                f'CREATE TABLE IF NOT EXISTS {name} ("_vt_id" char(64) PRIMARY KEY, "_vt_tenant" varchar(64) NOT NULL, '
                '"_vt_datasource" varchar(255) NOT NULL, "_vt_env" varchar(255) NOT NULL, "key" varchar(512), '
                '"value" text, "data" jsonb, "content" text, "format" varchar(16), "_vt_file" varchar(512), '
                '"_vt_managed_by" varchar(32), "_vt_repo" varchar(512), "_vt_branch" varchar(255), '
                '"_vt_commit" varchar(64), "_vt_updated_at" timestamptz NOT NULL DEFAULT now())',
                f'CREATE INDEX IF NOT EXISTS "{index}" ON {name} ("_vt_tenant", "_vt_datasource", "_vt_env")',
            ]
        return [
            f"CREATE TABLE IF NOT EXISTS {name} (`_vt_id` char(64) NOT NULL PRIMARY KEY, "
            "`_vt_tenant` varchar(64) NOT NULL, `_vt_datasource` varchar(255) NOT NULL, "
            "`_vt_env` varchar(255) NOT NULL, `key` varchar(512), `value` mediumtext, `data` json, "
            "`content` mediumtext, `format` varchar(16), `_vt_file` varchar(512), `_vt_managed_by` varchar(32), "
            "`_vt_repo` varchar(512), `_vt_branch` varchar(255), `_vt_commit` varchar(64), "
            "`_vt_updated_at` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), "
            "KEY `vt_env` (`_vt_tenant`, `_vt_datasource`, `_vt_env`)) DEFAULT CHARSET = utf8mb4",
        ]

    def _ensure_table(self, db: _Engine, table: str) -> None:
        """The table is made when it is first needed, and only varTrack's own is ever written: a table that exists with
        other columns is refused, never altered."""
        if table in self._ready:
            return
        started = time.monotonic()
        try:
            had = self._has_table(db, table)
            if not had:
                for statement in self._ddl(db, table):
                    db.execute(statement)
            columns = {str(r[0]).lower() for r in db.rows(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s",
                (db.scope(), table))}
        except Exception as exc:
            if self._refused(db, exc):
                raise SqlSyncError(f"the database user may not create table {table}: ask for CREATE, or run: "
                                   + "; ".join(self._ddl(db, table))) from None
            raise self._fail(db, exc, started) from None
        if "_vt_id" not in columns:
            raise SqlSyncError(f"table {table} is not a varTrack table: it has no _vt_id column")
        self._ready.add(table)

    @staticmethod
    def _refused(db: _Engine, exc: Exception) -> bool:
        if db.name == "postgres":
            return getattr(exc, "sqlstate", None) == "42501"
        return bool(exc.args) and exc.args[0] in (1044, 1142)

    # ── Writing: what a sync keeps for commit ────────────────────────────────

    def refuse_secrets(self, secret_fields: Collection[str], file_path: str) -> None:
        """A @secret() value is written like any value; the column is not encrypted by varTrack."""

    def _stage(self, env: str, table: str, labels: VarTrackLabels, sync_mode: SyncMode) -> _Staged:
        staged = self._staged.get(env)
        if staged is None:
            staged = self._staged[env] = _Staged(table=table, tenant=self._tenant_id, datasource=labels.datasource)
        elif staged.table != table:
            raise SqlSyncError(f"two files of this sync would write {env} to two tables: {staged.table} and {table}")
        staged.commit = labels.commit_sha[:12]
        staged.force = staged.force or sync_mode == SyncMode.GIT_UPSERT_ALL
        return staged

    def _row(self, labels: VarTrackLabels, *, rid: str, key: Optional[str] = None, value: Optional[str] = None,
             data: Any = None, content: Optional[str] = None, fmt: Optional[str] = None) -> tuple:
        meta = labels.as_mongo_meta()
        return (rid, self._tenant_id, labels.datasource, labels.env, key, value,
                None if data is None else json.dumps(data, default=str), content, fmt, meta["_vt_file"],
                meta["_vt_managed_by"], meta["_vt_repo"], meta["_vt_branch"], meta["_vt_commit"])

    def _write(self, *, flat_data: dict[str, str], sync_mode: SyncMode, datasource: str, env: str, repo: str,
               branch: str, commit_sha: str, file_path: str, labels: VarTrackLabels, total_sources: int,
               data: Any = None, source_text: str = "") -> dict[str, Any]:
        if _is_schema_file(data):
            raise SqlSyncError(f"{file_path} holds migrations: a file of migrations needs update_strategy: "
                               f"\"STRATEGY_SCHEMA\" on its datasource (this one stores config values)")
        db = self._open()
        table = self._table(env)
        self._ensure_table(db, table)
        staged = self._stage(env, table, labels, sync_mode)
        started = time.monotonic()
        try:
            if self._strategy == FILE:
                out = self._write_file(db, staged, flat_data, sync_mode, datasource, env, file_path, labels, data,
                                       source_text)
            else:
                out = self._write_keys(db, staged, flat_data, sync_mode, datasource, env, file_path, labels)
        except (SqlSyncError, SqlBusy, SqlUnreachable, ValueError, formats.Unrenderable):
            raise
        except Exception as exc:
            raise self._fail(db, exc, started) from None
        return {**out, "strategy": self._strategy}

    def _write_keys(self, db: _Engine, staged: _Staged, flat_data: dict[str, str], sync_mode: SyncMode,
                    datasource: str, env: str, file_path: str, labels: VarTrackLabels) -> dict[str, Any]:
        if sync_mode == SyncMode.GIT_UPSERT_ALL:
            plan = Plan(flat_data)
        else:
            plan = self._plan(flat_data, sync_mode, datasource, env, always=True)
        stored = format_keys(plan.write, self._key_format)
        for key, value in stored.items():
            rid = row_id(self._tenant_id, datasource, env, "key", key)
            staged.rows[rid] = self._row(labels, rid=rid, key=key, value=value)
        # What the file's other shape left, before the datasource's update_strategy changed: gone with this write.
        older = self._ids(db, staged.table, datasource, env, file_path, files=True)
        staged.deletes |= older
        return {"written": len(plan.write), "unchanged": plan.unchanged, "replaced": len(older),
                **({"note": plan.note, "sync_mode": plan.mode} if plan.note else {})}

    def _write_file(self, db: _Engine, staged: _Staged, flat_data: dict[str, str], sync_mode: SyncMode,
                    datasource: str, env: str, file_path: str, labels: VarTrackLabels, data: Any,
                    source_text: str) -> dict[str, Any]:
        out = file_output(source_text=source_text, file_path=file_path, data=data, flat_data=flat_data,
                          file_format=self._file_format, xml_root=self._xml_root)
        content, fmt = out.content.decode("utf-8"), out.fmt.name
        tree = data if data is not None else flat_data
        rid = row_id(self._tenant_id, datasource, env, "file", file_path)

        def held() -> Optional[tuple]:
            found = db.rows(f"SELECT {self._q(db, 'data')}, {self._q(db, 'content')}, {self._q(db, 'format')} "
                            f"FROM {self._qualified(db, staged.table)} WHERE {self._q(db, '_vt_id')} = %s", (rid,))
            return (self._json(found[0][0]), found[0][1], found[0][2]) if found else None

        same = [False]

        def compare(live: Optional[tuple]) -> tuple[dict, int]:
            if live is not None and _canonical(live[0]) == _canonical(tree) and live[1] == content and live[2] == fmt:
                same[0] = True
                return {}, len(flat_data)
            return flat_data, 0

        if sync_mode == SyncMode.GIT_UPSERT_ALL:
            plan = Plan(flat_data)
        else:
            plan = self._look(flat_data, held, compare)
        if sync_mode == SyncMode.GIT_UPSERT_ALL or not same[0]:
            staged.rows[rid] = self._row(labels, rid=rid, data=tree, content=content, fmt=fmt)
        # The file's key rows, left before the datasource's update_strategy changed: gone with this write.
        older = self._ids(db, staged.table, datasource, env, file_path, files=False)
        staged.deletes |= older
        return {"written": len(flat_data) if staged.rows.get(rid) else 0, "unchanged": plan.unchanged,
                "replaced": len(older), **({"note": plan.note, "sync_mode": plan.mode} if plan.note else {})}

    def _ids(self, db: _Engine, table: str, datasource: str, env: str, file_path: str, *, files: bool) -> set[str]:
        """The ids of the rows of *file_path* in the shape this write does not keep: the file's row when keys are
        written, the file's key rows when the file is."""
        null = f"{self._q(db, 'key')} IS NULL" if files else f"{self._q(db, 'key')} IS NOT NULL"
        found = db.rows(f"SELECT {self._q(db, '_vt_id')} FROM {self._qualified(db, table)} WHERE "
                        f"{self._q(db, '_vt_tenant')} = %s AND {self._q(db, '_vt_datasource')} = %s AND "
                        f"{self._q(db, '_vt_env')} = %s AND {self._q(db, '_vt_file')} = %s AND {null}",
                        (self._tenant_id, datasource, env, file_path))
        return {str(r[0]) for r in found}

    @staticmethod
    def _json(value: Any) -> Any:
        """A json column as the driver gives it: Postgres parsed, MySQL as text."""
        return json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value

    # ── Prune: kept for commit ───────────────────────────────────────────────

    def delete_keys(self, keys: "Collection[str]", *, datasource: str, env: str) -> int:
        """Keep the deletion of *keys* for commit; how many of them the table holds now."""
        if not keys:
            return 0
        db = self._open()
        table = self._table(env)
        if not self._has_table(db, table):
            return 0                                          # nothing was ever written: nothing to delete
        self._ensure_table(db, table)
        stored = format_keys({k: "" for k in keys}, self._key_format)
        ids = [row_id(self._tenant_id, datasource, env, "key", key) for key in stored]
        held = self._existing(db, table, ids)
        staged = self._staged.setdefault(env, _Staged(table=table, tenant=self._tenant_id, datasource=datasource))
        staged.deletes |= held
        return len(held)

    def delete_file_data(self, datasource: str, env: str, file_path: str) -> int:
        """Keep the deletion of the row of *file_path* for commit."""
        db = self._open()
        table = self._table(env)
        if not self._has_table(db, table):
            return 0                                          # nothing was ever written: nothing to delete
        self._ensure_table(db, table)
        found = db.rows(f"SELECT {self._q(db, '_vt_id')} FROM {self._qualified(db, table)} WHERE "
                        f"{self._q(db, '_vt_tenant')} = %s AND {self._q(db, '_vt_datasource')} = %s AND "
                        f"{self._q(db, '_vt_env')} = %s AND {self._q(db, '_vt_file')} = %s",
                        (self._tenant_id, datasource, env, file_path))
        ids = {str(r[0]) for r in found}
        staged = self._staged.setdefault(env, _Staged(table=table, tenant=self._tenant_id, datasource=datasource))
        staged.deletes |= ids
        return len(ids)

    def _existing(self, db: _Engine, table: str, ids: list[str]) -> set[str]:
        held: set[str] = set()
        for start in range(0, len(ids), _BATCH):
            batch = ids[start:start + _BATCH]
            found = db.rows(f"SELECT {self._q(db, '_vt_id')} FROM {self._qualified(db, table)} WHERE "
                            f"{self._q(db, '_vt_id')} IN ({','.join(['%s'] * len(batch))})", tuple(batch))
            held |= {str(r[0]) for r in found}
        return held

    # ── Commit: one transaction for an environment ───────────────────────────

    @contextmanager
    def _transaction(self, db: _Engine, table: str, env: str) -> Iterator[None]:
        """One transaction, and the lock of the environment: two syncs of it wait for each other, the second writing on
        top of the first. The lock is the database's own, so a worker that dies frees it."""
        key = f"vartrack:values:{db.database}.{table}:{self._tenant_id}:{env}"
        if db.name == "postgres":
            with db.conn.transaction():
                db.execute("SELECT pg_advisory_xact_lock(%s)",
                           (int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True),))
                yield
            return
        name = key if len(key) <= 64 else "vartrack:" + hashlib.sha256(key.encode()).hexdigest()[:40]
        if db.rows("SELECT GET_LOCK(%s, %s)", (name, int(db.lock_seconds)))[0][0] != 1:
            raise SqlBusy(f"another sync holds the lock of {env} in {table}")
        try:
            db.conn.begin()
            try:
                yield
                db.conn.commit()
            except BaseException:
                try:
                    db.conn.rollback()
                except Exception:
                    pass
                raise
        finally:
            try:
                db.rows("SELECT RELEASE_LOCK(%s)", (name,))
            except Exception:
                db.close()

    def commit(self, env: str) -> str | None:
        """Write what was kept for *env* in one transaction. The commit it came from, or None when nothing changed."""
        staged = self._staged.pop(env, None)
        if staged is None or not (staged.rows or staged.deletes):
            return None
        db = self._open()
        started = time.monotonic()
        written = deleted = 0
        try:
            with self._transaction(db, staged.table, env):
                written = self._upsert(db, staged)
                deleted = self._delete(db, staged)
                if self._channel and (written or deleted):
                    payload = json.dumps({"tenant": self._tenant_id, "datasource": staged.datasource, "env": env,
                                          "table": staged.table, "commit": staged.commit, "written": written,
                                          "deleted": deleted}, sort_keys=True)
                    db.execute("SELECT pg_notify(%s, %s)", (self._channel, payload))
        except (SqlBusy, SqlUnreachable, SqlSyncError):
            raise
        except Exception as exc:
            raise self._fail(db, exc, started) from None
        logger.info("sql: %s: %d rows written, %d deleted in %s", env, written, deleted, staged.table)
        return staged.commit or "committed"

    def _run(self, db: _Engine, query: str, args: tuple) -> int:
        with db.conn.cursor() as cursor:
            cursor.execute(query, args)
            return max(int(cursor.rowcount or 0), 0)

    def _upsert(self, db: _Engine, staged: _Staged) -> int:
        """The rows, in id order (two writers that meet lock rows in the same order), a thousand to a statement."""
        postgres = db.name == "postgres"
        q = lambda column: self._q(db, column)                                        # noqa: E731
        table = self._qualified(db, staged.table)
        names = ", ".join(q(c) for c in _COLUMNS) + f", {q('_vt_updated_at')}"
        slot = ["%s::jsonb" if postgres and c == "data" else "%s" for c in _COLUMNS]
        now = "now()" if postgres else "CURRENT_TIMESTAMP(6)"
        row = f"({', '.join(slot)}, {now})"
        sets = [f"{q(c)} = EXCLUDED.{q(c)}" if postgres else f"{q(c)} = VALUES({q(c)})" for c in _COLUMNS[1:]]
        sets.append(f"{q('_vt_updated_at')} = {now}")
        guard = "" if staged.force else " WHERE " + " OR ".join(
            f"t.{q(c)} IS DISTINCT FROM EXCLUDED.{q(c)}" for c in _CONTENT)
        tail = (f"ON CONFLICT ({q('_vt_id')}) DO UPDATE SET {', '.join(sets)}{guard}"
                if postgres else f"ON DUPLICATE KEY UPDATE {', '.join(sets)}")
        total = 0
        ids = sorted(staged.rows)
        for start in range(0, len(ids), _BATCH):
            batch = [staged.rows[i] for i in ids[start:start + _BATCH]]
            args = tuple(value for r in batch for value in r)
            target = f"{table} AS t" if postgres else table
            done = self._run(db, f"INSERT INTO {target} ({names}) VALUES {', '.join([row] * len(batch))} {tail}", args)
            total += done if postgres else len(batch)          # MySQL counts an update as two
        return total

    def _delete(self, db: _Engine, staged: _Staged) -> int:
        total = 0
        ids = sorted(staged.deletes - set(staged.rows))
        for start in range(0, len(ids), _BATCH):
            batch = ids[start:start + _BATCH]
            total += self._run(db, f"DELETE FROM {self._qualified(db, staged.table)} WHERE "
                                   f"{self._q(db, '_vt_id')} IN ({','.join(['%s'] * len(batch))})", tuple(batch))
        return total

    # ── Reading, and drift ───────────────────────────────────────────────────

    def read_values(self, keys: "Collection[str]", datasource: str, env: str) -> "dict[str, str]":
        """The values of *keys* as the table holds them. {} for an environment whose table is not there yet."""
        if not keys:
            return {}
        try:
            db = self._open()
            table = self._table(env)
            if not self._has_table(db, table):
                return {}
            return self._read_files(db, table, keys, datasource, env) if self._strategy == FILE \
                else self._read_keys(db, table, keys, datasource, env)
        except Exception as exc:
            return self._read_failed(exc, "SqlSink.read_values")

    def _read_keys(self, db: _Engine, table: str, keys: "Collection[str]", datasource: str, env: str) -> dict[str, str]:
        wanted: dict[str, str] = {}                      # {the key as stored: the key as Git has it}
        for key in keys:
            wanted[next(iter(format_keys({key: ""}, self._key_format)))] = key
        by_id = {row_id(self._tenant_id, datasource, env, "key", stored): stored for stored in wanted}
        out: dict[str, str] = {}
        ids = sorted(by_id)
        for start in range(0, len(ids), _BATCH):
            batch = ids[start:start + _BATCH]
            found = db.rows(f"SELECT {self._q(db, '_vt_id')}, {self._q(db, 'value')} FROM "
                            f"{self._qualified(db, table)} WHERE {self._q(db, '_vt_id')} IN "
                            f"({','.join(['%s'] * len(batch))})", tuple(batch))
            for rid, value in found:
                if value is not None:
                    out[wanted[by_id[str(rid)]]] = str(value)
        return out

    def _read_files(self, db: _Engine, table: str, keys: "Collection[str]", datasource: str, env: str) -> dict[str, str]:
        wanted = set(keys)
        out: dict[str, str] = {}
        found = db.rows(f"SELECT {self._q(db, 'data')} FROM {self._qualified(db, table)} WHERE "
                        f"{self._q(db, '_vt_tenant')} = %s AND {self._q(db, '_vt_datasource')} = %s AND "
                        f"{self._q(db, '_vt_env')} = %s AND {self._q(db, 'data')} IS NOT NULL",
                        (self._tenant_id, datasource, env))
        for (data,) in found:
            for key, value in _flatten(self._json(data) or {}).items():
                if key in wanted:
                    out.setdefault(key, value)
        return out

    def drift_note(self, env: str) -> str:
        """When varTrack last wrote *env*, said about a difference found in it: a table is edited by hand with no one
        to say who. On Postgres that keeps commit timestamps, the time of the edit is told too."""
        try:
            db = self._open()
            table = self._table(env)
            if not self._has_table(db, table):
                return ""
            q, name = (lambda c: self._q(db, c)), self._qualified(db, table)
            where = (f"{q('_vt_tenant')} = %s AND {q('_vt_datasource')} = %s AND {q('_vt_env')} = %s")
            args = (self._tenant_id, self._datasource(), env)
            last = db.rows(f"SELECT max({q('_vt_updated_at')}) FROM {name} WHERE {where}", args)[0][0]
            if last is None:
                return ""
            edited = None
            if db.name == "postgres" and str(db.rows("SHOW track_commit_timestamp")[0][0]) == "on":
                edited = db.rows(f"SELECT max(pg_xact_commit_timestamp(xmin)) FROM {name} WHERE {where} AND "
                                 f"pg_xact_commit_timestamp(xmin) > {q('_vt_updated_at')} + interval '10 seconds'",
                                 args)[0][0]
            wrote = f"varTrack last wrote it at {self._utc(last)}"
            return (f"changed outside varTrack at {self._utc(edited)}, after {wrote}" if edited is not None
                    else f"changed outside varTrack after {wrote}")
        except Exception as exc:
            logger.debug("sql drift note of %s not read: %s", env, exc)
            return ""

    def _datasource(self) -> str:
        return str(self._rule.get("datasource") or self._settings.name)

    @staticmethod
    def _utc(moment: Any) -> str:
        if moment.tzinfo is not None:
            from datetime import timezone
            moment = moment.astimezone(timezone.utc)
        return moment.strftime("%Y-%m-%d %H:%M:%S UTC")

    def close(self) -> None:
        self._staged.clear()
        if self._db is not None:
            self._db.close()
            self._db = None

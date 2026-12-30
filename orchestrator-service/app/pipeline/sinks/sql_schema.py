"""
app/pipeline/sinks/sql_schema.py
────────────────────────────────
A SQL database (Postgres or MySQL) whose structure is kept in Git as numbered migrations:

    migrations:
      "0001_init":
        sql: CREATE TABLE users (id bigserial PRIMARY KEY, email varchar(255) NOT NULL UNIQUE);
      "0002_phone_index":
        sql: CREATE INDEX CONCURRENTLY users_email ON users (email);
        transaction: false

A sync takes the database's lock, reads the history table, and runs the migrations it has not recorded, in the order
of their names. A migration that was applied is never run again, and one that was edited since fails the file before
anything runs. Nothing is undone: a migration that fails stops the file, and the ones before it stay applied.

Postgres runs a migration and records it in one transaction, unless it says ``transaction: false``. MySQL commits
each schema statement on its own, so a MySQL migration holds one statement.

A datasource is a server and the database it connects to first. The rule's destination_template names the **database**
a sync of an environment changes (``orders_{env}``); without one, a sync changes the datasource's ``database``. Each
database has its own history table, lock and fingerprint. varTrack never creates a database.
"""
from __future__ import annotations

import fnmatch
import hashlib
import logging
import re
import ssl
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from app import errors
from app.pipeline.sinks import sql_definitions, sql_shape, sql_text, sql_warnings
from app.pipeline.sinks.base import UNREADABLE, BaseSink
from app.pipeline.sinks.key_formatter import resolve_destination
from app.pipeline.sinks.sql_definitions import Definition
from app.tasks.payload import extract_prune_config

logger = logging.getLogger(__name__)

STRATEGY = "STRATEGY_SCHEMA"
_ENGINES = ("postgres", "mysql")
_MIGRATION_ID = re.compile(r"^[0-9]{4}_[a-z0-9_]+$")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_FINGERPRINT = "_fingerprint"                  # its row in the history table; no migration id starts with "_"
_STATEMENT_SECONDS = 240                       # below Celery's soft limit
_LOCK_SECONDS = 10
_DEFINITION_CAP = 200_000                       # characters of a definition's text the web UI is sent
_ENDS_A_TRANSACTION = ("begin", "start", "commit", "rollback", "abort")
# What says "not now" rather than "not this": lock not available, deadlock, serialization.
_BUSY_SQLSTATES = ("55P03", "40P01", "40001")
_BUSY_ERRNOS = (1205, 1213)
_LOST_ERRNOS = (2003, 2006, 2013)
_CHANGED_BY_HAND = "changed outside varTrack since the last sync: "


class SchemaFileError(ValueError):
    """The file is not a SQL schema file."""


def _when(value: Any) -> str:
    """A history table's time as ISO 8601 in UTC (MySQL hands back a time without a zone)."""
    if not isinstance(value, datetime):
        return str(value or "")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def database_of(settings: Any, rule_config: dict, tenant_id: str, env: str) -> str:
    """The database a sync of *env* changes: destination_template, else the datasource's database. Raises ValueError
    for a name that is not a plain identifier."""
    template = str(rule_config.get("destination_template") or "")
    if not template:
        return str(settings.get("database") or "")
    # An environment is a branch's name (release/1.0): what is not a letter, a digit or _ becomes _.
    safe = {"tenant": re.sub(r"[^A-Za-z0-9_]", "_", tenant_id), "env": re.sub(r"[^A-Za-z0-9_]", "_", env)}
    try:
        name = resolve_destination(template, **safe)
    except (KeyError, IndexError, ValueError):
        raise ValueError(f"destination_template {template!r} may use {{env}} and {{tenant}} only") from None
    if not _IDENTIFIER.match(name):
        raise ValueError(f"destination_template {template!r} gives {name!r} for {env!r}, which is not a database name "
                         f"(letters, digits and _, at most 63)")
    return name


class SqlSyncError(RuntimeError):
    """The database cannot be brought to what the file says."""


class SqlUnreachable(ConnectionError):
    """The database was not reached, or the connection was lost."""


class SqlBusy(TimeoutError):
    """Something else holds a lock the sync needs: a later try can get it."""


@dataclass(frozen=True)
class Migration:
    id: str
    sql: str
    transaction: bool = True
    leaves: tuple[tuple[str, str], ...] = ()       # (kind, name) the step leaves behind
    removes: tuple[tuple[str, str], ...] = ()      # (kind, name) a destructive step takes away

    def said(self) -> list[tuple[str, str, bool]]:
        """(kind, name, whether it is there when the step is done)."""
        return [(k, n, True) for k, n in self.leaves] + [(k, n, False) for k, n in self.removes]

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def _bool(value: Any, where: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise SchemaFileError(f"{where} must be true or false")


_OBJECT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")


def _objects(value: Any, where: str) -> tuple[tuple[str, str], ...]:
    """The (kind, name) pairs of a leaves or removes block."""
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise SchemaFileError(f"{where} must be a section naming {', '.join(sql_shape.OBJECT_KINDS)}")
    unknown = sorted(str(k) for k in value if k not in sql_shape.OBJECT_KINDS)
    if unknown:
        raise SchemaFileError(f"{where}: unknown key {', '.join(unknown)} (known: {', '.join(sql_shape.OBJECT_KINDS)})")
    out: list[tuple[str, str]] = []
    for kind in sql_shape.OBJECT_KINDS:
        names = value.get(kind) or []
        if not isinstance(names, list):
            raise SchemaFileError(f"{where}.{kind} must be a list of names")
        for name in names:
            if not isinstance(name, str) or not _OBJECT.match(name):
                raise SchemaFileError(f"{where}.{kind}: {name!r} is not a name")
            if kind in ("columns", "constraints") and "." not in name:
                raise SchemaFileError(f"{where}.{kind}: {name} is written table.{sql_shape.word(kind)}")
            out.append((kind, name))
    return tuple(out)


def parse(data: Any) -> list[Migration]:
    """The migrations of a schema file, in the order they run. Raises SchemaFileError for anything the sink would
    have to guess about or leave out."""
    if not isinstance(data, dict):
        raise SchemaFileError("the file must hold a migrations section")
    unknown = sorted(str(k) for k in data if k not in ("migrations", "definitions"))
    if unknown:
        raise SchemaFileError(f"the file: unknown key {', '.join(unknown)} (known: migrations, definitions)")
    migrations = data.get("migrations") or {}
    if not isinstance(migrations, dict):
        raise SchemaFileError("migrations must be a section")
    out = []
    for name in sorted(migrations, key=str):
        where, block = f"migrations.{name}", migrations[name]
        if not _MIGRATION_ID.match(str(name)) or len(str(name)) > 255:
            raise SchemaFileError(f"{where}: a migration is named like 0001_add_users")
        if not isinstance(block, dict):
            raise SchemaFileError(f"{where} must be a section with sql")
        unknown = sorted(str(k) for k in block if k not in ("sql", "transaction", "destructive", "leaves", "removes"))
        if unknown:
            raise SchemaFileError(f"{where}: unknown key {', '.join(unknown)} "
                                  f"(known: sql, transaction, destructive, leaves, removes)")
        sql = block.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            raise SchemaFileError(f"{where}.sql is required")
        # destructive is the reviewer's word that the SQL may drop something; the file's CUE schema enforces it.
        _bool(block.get("destructive", False), f"{where}.destructive")
        out.append(Migration(str(name), sql, _bool(block.get("transaction", True), f"{where}.transaction"),
                             _objects(block.get("leaves"), f"{where}.leaves"),
                             _objects(block.get("removes"), f"{where}.removes")))
    return out


def problem_of(migration: Migration, engine: str) -> Optional[str]:
    """Why this migration cannot run on *engine*, known before anything does."""
    found = sql_text.statements(migration.sql, engine)
    if not found:
        return f"migration {migration.id} holds no statement"
    if engine == "mysql":
        if len(found) > 1:
            return (f"migration {migration.id} holds {len(found)} statements: MySQL commits each schema statement "
                    f"on its own, so write one migration for each")
        return None
    if not migration.transaction:
        if len(found) > 1:
            return f"migration {migration.id} has transaction: false, which takes one statement"
        return None
    for statement in found:
        if sql_text.first_word(statement) in _ENDS_A_TRANSACTION:
            return (f"migration {migration.id} begins or ends a transaction itself: the sink does, so take "
                    f"{sql_text.first_word(statement).upper()} out")
    return None


@dataclass(frozen=True)
class _Step:
    """One definition to make again, or to drop."""
    verb: str                                      # create, replace or drop
    kind: str                                      # view or function
    name: str
    definition: Optional[Definition] = None        # not for a drop

    @property
    def label(self) -> str:
        return f"{self.verb} {self.kind} {self.name}"


_PAST = {"create": "created", "replace": "replaced", "drop": "dropped"}


@dataclass
class _Plan:
    pending: list[Migration]
    problems: list[str]
    reports: list[str]
    unchanged: int
    adopt: list[Migration] = field(default_factory=list)       # what the rule says a live database already has
    found: dict[str, str] = field(default_factory=dict)        # {step: what is already there}, for the dry run
    first_run: bool = False                                    # no migration is recorded yet


class _CheckFailed(Exception):
    """What a step names that it leaves or removes is not as it says."""


class _DefinitionFailed(_CheckFailed):
    """A definition that cannot be made or dropped, said in the words the operator reads."""


# ── The two engines ───────────────────────────────────────────────────────────

class _Engine:
    """One connection, and what the two databases say differently."""

    name = ""
    port = 0
    groups = False                       # whether the definitions of a sync are made in one transaction

    def __init__(self, settings: Any, database: str) -> None:
        self.settings = settings
        self.table = str(settings.get("history_table") or "vartrack_schema_history")
        if not _IDENTIFIER.match(self.table):
            raise ValueError(f"sql datasource {settings.name}: history_table must be a plain table name")
        self.database = database
        self.statement_seconds = settings.seconds("statement_timeout") or _STATEMENT_SECONDS
        self.lock_seconds = settings.seconds("lock_timeout") or _LOCK_SECONDS
        self.connect_seconds = max(1, int(settings.get("connect_timeout_ms") or 10_000) // 1000)
        self.password = settings.secret("password") or ""
        self.tls = bool(settings.get("ssl") or settings.get("ssl_ca_path"))
        self.unverified = bool(settings.get("ssl_allow_invalid_certificates"))
        self.conn: Any = None

    def where(self) -> dict[str, Any]:
        s = self.settings
        return {"host": s.get("host"), "port": int(s.get("port") or self.port), "user": s.get("username"),
                "password": self.password, "connect_timeout": self.connect_seconds}

    def said(self, exc: BaseException) -> str:
        """The driver's message, without the password."""
        text = f"{type(exc).__name__}: {exc}".strip()
        return text.replace(self.password, "***") if self.password else text

    def told(self, exc: BaseException) -> str:
        """What a person is told about a statement the database refused: its message without the lines that quote a row,
        or a sentence and an id. The full text is in the log under the id."""
        return errors.public(exc, doing="run the statement", store=self.name or "the database")

    def connect(self) -> None:
        if self.conn is not None:
            return
        failure = ""
        try:
            self.conn = self.open()
        except ImportError:
            raise
        except Exception as exc:
            failure = self.said(exc)
        # Raised out of the except block: the driver's exception is not kept, so a traceback in the log cannot
        # print what it holds.
        if failure:
            raise SqlUnreachable(f"cannot connect to database {self.database} on {self.settings.get('host')}: {failure}")

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def rows(self, query: str, args: Optional[tuple] = None) -> list[tuple]:
        with self.conn.cursor() as cursor:
            cursor.execute(query, args)
            return list(cursor.fetchall()) if cursor.description else []

    def execute(self, query: str, args: Optional[tuple] = None) -> None:
        with self.conn.cursor() as cursor:
            cursor.execute(query, args)

    def records(self) -> dict[str, dict]:
        """{id: the history row}; {} when there is no history table yet."""
        if not self.has_history():
            return {}
        found = self.rows(f"SELECT id, sha256, sql_text, file, how FROM {self.qualified()}")
        return {r[0]: {"sha256": r[1], "sql": r[2], "file": r[3], "how": r[4]} for r in found}

    def record(self, row: tuple) -> None:
        """id, sha256, sql_text, commit_sha, duration_ms, rule, file, how."""
        self.execute(f"INSERT INTO {self.qualified()} (id, sha256, sql_text, commit_sha, duration_ms, rule, file, how) "
                     f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", row)

    def keep_fingerprint(self, shape: dict, commit: str, rule: str) -> None:
        """The shape as canonical JSON, in the row's sql_text; sha256 is the hash of that text."""
        self.execute(f"DELETE FROM {self.qualified()} WHERE id = %s", (_FINGERPRINT,))
        self.record((_FINGERPRINT, sql_shape.digest(shape), sql_shape.canonical(shape), commit, 0, rule, "", "ran"))

    def shape(self) -> dict:
        """The base tables, columns, indexes and constraints, without the history table's."""
        shape = sql_shape.empty()
        for kind in sql_shape.KINDS:
            for query, args in self.shape_queries(kind):
                try:
                    found = self.rows(query, args)
                except Exception:
                    if "vartrack: checks" not in query:
                        raise
                    found = []                  # a server too old for CHECK constraints
                for row in found:
                    if kind == "tables":
                        shape["tables"][str(row[0])] = {}
                    elif kind == "columns":
                        default = None if row[4] is None else str(row[4])
                        shape["columns"][f"{row[0]}.{row[1]}"] = {"type": str(row[2]), "null": bool(row[3]),
                                                                  "default": default}
                    elif kind == "indexes":
                        shape["indexes"][str(row[1])] = {"table": str(row[0]), "def": str(row[2]),
                                                         "valid": bool(row[3])}
                    else:
                        shape["constraints"][f"{row[0]}.{row[1]}"] = {"table": str(row[0]), "def": str(row[2])}
        # A table that holds config values (it has a _vt_id column, see sql.py) changes with every sync of a values
        # datasource, as the history table does: it is not the database's structure.
        values = {key[:-len("._vt_id")] for key in shape["columns"] if key.endswith("._vt_id")}
        if values:
            shape["tables"] = {t: v for t, v in shape["tables"].items() if t not in values}
            shape["columns"] = {k: v for k, v in shape["columns"].items() if k.rsplit(".", 1)[0] not in values}
            shape["indexes"] = {k: v for k, v in shape["indexes"].items() if v["table"] not in values}
            shape["constraints"] = {k: v for k, v in shape["constraints"].items() if v["table"] not in values}
        return shape

    def views(self) -> set[str]:
        """The names of the views (and of Postgres's materialized views), as the shape names a table."""
        return {str(r[0]) for r in self.rows(*self.view_query())}

    # ── definitions ──

    def seen_hashes(self) -> dict[str, str]:
        """{id: the sha256 of the database's own text of a definition, right after varTrack made it}."""
        found = self.rows(f"SELECT id, seen_sha256 FROM {self.qualified()} WHERE how = %s", (sql_definitions.HOW,))
        return {str(r[0]): str(r[1]) for r in found if r[1]}

    def keep_definition(self, definition: Definition, commit: str, rule: str, file_path: str) -> None:
        """Record *definition* as made, with the sha256 of the text the database now holds of it."""
        seen = self.definition_text(definition.kind, definition.name) or ""
        self.execute(f"DELETE FROM {self.qualified()} WHERE id = %s", (definition.id,))
        self.record((definition.id, definition.sha256, definition.text, commit, 0, rule, file_path,
                     sql_definitions.HOW))
        # The text itself, beside its hash: only it can say what a hand change was (the hash says that there was one).
        self.execute(f"UPDATE {self.qualified()} SET seen_sha256 = %s, seen_text = %s WHERE id = %s",
                     (hashlib.sha256(seen.encode("utf-8")).hexdigest(), seen, definition.id))

    def definition_row(self, record_id: str) -> Optional[tuple[str, Optional[str]]]:
        """(Git's text, the database's own text right after varTrack made it) of a definition, None without a row."""
        found = self.rows(f"SELECT sql_text, seen_text FROM {self.qualified()} WHERE id = %s AND how = %s",
                          (record_id, sql_definitions.HOW))
        return (str(found[0][0]), None if found[0][1] is None else str(found[0][1])) if found else None

    def forget(self, record_id: str) -> None:
        self.execute(f"DELETE FROM {self.qualified()} WHERE id = %s", (record_id,))

    def make(self, definition: Definition) -> None:
        self.execute(definition.statement(self.named(definition.name)))

    @contextmanager
    def grouped(self) -> Iterator[None]:
        """What the definitions of one sync run in: one transaction where the server has them, else none."""
        yield

    @contextmanager
    def attempt(self) -> Iterator[None]:
        """One statement that may fail without taking the group with it."""
        yield

    # ── per engine ──

    def open(self) -> Any:
        raise NotImplementedError

    def session(self) -> None:
        """The session's settings; set again before each migration, which may have changed them."""
        raise NotImplementedError

    def qualified(self) -> str:
        raise NotImplementedError

    def has_history(self) -> bool:
        raise NotImplementedError

    def history_rows(self, limit: int) -> tuple[list[tuple], int, Optional[tuple]]:
        """(the newest rows, how many there are, the fingerprint's row) of the history table; nothing when it is not
        there. A row: id, sha256, the first 200 characters of sql_text, commit_sha, applied_at, duration_ms, file, how."""
        if not self.has_history():
            return [], 0, None
        table = self.qualified()
        found = self.rows(f"SELECT id, sha256, LEFT(sql_text, 200), commit_sha, applied_at, duration_ms, file, how "
                          f"FROM {table} WHERE id <> %s ORDER BY applied_at DESC, id LIMIT %s", (_FINGERPRINT, limit))
        total = self.rows(f"SELECT COUNT(*) FROM {table} WHERE id <> %s", (_FINGERPRINT,))
        shape = self.rows(f"SELECT commit_sha, applied_at FROM {table} WHERE id = %s", (_FINGERPRINT,))
        return found, int(total[0][0]), (shape[0] if shape else None)

    def create_history(self) -> None:
        raise NotImplementedError

    def scope(self) -> str:
        """What information_schema calls the place of the history table."""
        raise NotImplementedError

    def shape_queries(self, kind: str) -> list[tuple[str, tuple]]:
        """(query, args) of the rows of one kind of object. Tables: (table). Columns: (table, name, type, nullable,
        default). Indexes: (table, name, definition, valid). Constraints: (table, name, definition)."""
        raise NotImplementedError

    def view_query(self) -> tuple[str, tuple]:
        raise NotImplementedError

    def named(self, name: str) -> str:
        """*name*, as the statement that makes it writes it."""
        raise NotImplementedError

    def definition_text(self, kind: str, name: str) -> Optional[str]:
        """The database's own text of a view or function; None when it is not there."""
        raise NotImplementedError

    def drop_definition(self, kind: str, name: str) -> None:
        """Drop it if it is there. Never with CASCADE: what depends on it makes this fail."""
        raise NotImplementedError

    def rows_of(self, table: str) -> Optional[int]:
        """The server's estimate of the rows of *table* (written as the file writes it); None when it has none."""
        raise NotImplementedError

    def columns_changed(self, exc: BaseException) -> bool:
        """Whether *exc* is the server refusing to replace a view whose columns differ."""
        return False

    def still_used(self, exc: BaseException) -> Optional[str]:
        """What the server says depends on what a drop was asked to drop; None when *exc* is not that."""
        return None

    def already_there(self, exc: BaseException) -> bool:
        """Whether *exc* is the server saying the table it was asked to create exists."""
        return False

    @contextmanager
    def locked(self) -> Iterator[None]:
        raise NotImplementedError

    def apply(self, migration: Migration, row: Any, check: Optional[Callable[[], None]] = None) -> None:
        """Run *migration*, then check() what it left, then record row(): a step that fails its check is not recorded
        (on Postgres in a transaction, it is not there at all)."""
        raise NotImplementedError

    def failure(self, exc: Exception, elapsed: float) -> tuple[type[Exception], str]:
        raise NotImplementedError


class _Postgres(_Engine):
    name, port = "postgres", 5432
    groups = True
    schema = ""

    def open(self) -> Any:
        import psycopg

        options = {**self.where(), "dbname": self.database, "application_name": "vartrack"}
        options["connect_timeout"] = max(2, self.connect_seconds)
        if self.tls:
            if self.unverified:
                options["sslmode"] = "require"
            else:
                options["sslmode"] = "verify-full"
                options["sslrootcert"] = self.settings.get("ssl_ca_path") or "system"
        conn = psycopg.connect(autocommit=True, **options)
        self.conn = conn
        # Kept, so that a migration that changes search_path does not move the history.
        self.schema = str(self.rows("SELECT current_schema()")[0][0] or "public")
        return conn

    def session(self) -> None:
        for setting, seconds in (("statement_timeout", self.statement_seconds), ("lock_timeout", self.lock_seconds)):
            self.execute("SELECT set_config(%s, %s, false)", (setting, f"{seconds * 1000}ms"))

    def qualified(self) -> str:
        return '"%s"."%s"' % (self.schema.replace('"', '""'), self.table)

    def has_history(self) -> bool:
        return bool(self.rows("SELECT 1 FROM pg_tables WHERE schemaname = %s AND tablename = %s",
                              (self.schema, self.table)))

    def create_history(self) -> None:
        self.execute(f"CREATE TABLE IF NOT EXISTS {self.qualified()} (id varchar(255) PRIMARY KEY, "
                     "sha256 char(64) NOT NULL, sql_text text NOT NULL, commit_sha varchar(64) NOT NULL, "
                     "applied_at timestamptz NOT NULL DEFAULT now(), duration_ms bigint NOT NULL, "
                     "rule varchar(255) NOT NULL, file varchar(1024) NOT NULL, "
                     "how varchar(16) NOT NULL DEFAULT 'ran', seen_sha256 char(64) NULL, seen_text text NULL)")

    def scope(self) -> str:
        return self.schema

    def shape_queries(self, kind: str) -> list[tuple[str, tuple]]:
        # A name in another schema than the history table's carries its schema.
        table = "CASE WHEN n.nspname = %s THEN t.relname ELSE n.nspname || '.' || t.relname END"
        where = ("n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_' "
                 "AND t.relkind IN ('r', 'p') AND t.relname <> %s AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                 "WHERE d.classid = 'pg_class'::regclass AND d.objid = t.oid AND d.deptype = 'e')")
        schema = (self.schema, self.schema)
        if kind == "tables":
            return [(f"/* vartrack: tables */ SELECT {table} FROM pg_class t "
                     f"JOIN pg_namespace n ON n.oid = t.relnamespace WHERE {where}", (self.schema, self.table))]
        if kind == "columns":
            return [(f"/* vartrack: columns */ SELECT {table}, a.attname, format_type(a.atttypid, a.atttypmod), "
                     f"NOT a.attnotnull, pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a "
                     f"JOIN pg_class t ON t.oid = a.attrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
                     f"LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
                     f"WHERE a.attnum > 0 AND NOT a.attisdropped AND {where}", (self.schema, self.table))]
        if kind == "indexes":
            # The index behind a primary or unique key is that constraint's: it is said once, as the constraint.
            return [(f"/* vartrack: indexes */ SELECT {table}, "
                     f"CASE WHEN n.nspname = %s THEN i.relname ELSE n.nspname || '.' || i.relname END, "
                     f"pg_get_indexdef(x.indexrelid), x.indisvalid FROM pg_index x "
                     f"JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid "
                     f"JOIN pg_namespace n ON n.oid = t.relnamespace WHERE {where} AND NOT EXISTS "
                     f"(SELECT 1 FROM pg_constraint c WHERE c.conindid = x.indexrelid AND c.contype IN ('p', 'u', 'x'))",
                     (*schema, self.table))]
        return [(f"/* vartrack: constraints */ SELECT {table}, con.conname, pg_get_constraintdef(con.oid) "
                 f"FROM pg_constraint con JOIN pg_class t ON t.oid = con.conrelid "
                 f"JOIN pg_namespace n ON n.oid = t.relnamespace "
                 f"WHERE con.contype IN ('p', 'u', 'f', 'c', 'x') AND {where}", (self.schema, self.table))]

    @contextmanager
    def locked(self) -> Iterator[None]:
        key = int.from_bytes(hashlib.sha256(f"vartrack:{self.table}".encode()).digest()[:8], "big", signed=True)
        self.execute("SELECT pg_advisory_lock(%s)", (key,))       # waits lock_timeout; a lost session frees it
        try:
            yield
        finally:
            try:
                self.execute("SELECT pg_advisory_unlock(%s)", (key,))
            except Exception:
                self.close()

    def view_query(self) -> tuple[str, tuple]:
        return ("/* vartrack: views */ SELECT CASE WHEN n.nspname = %s THEN t.relname "
                "ELSE n.nspname || '.' || t.relname END FROM pg_class t JOIN pg_namespace n ON n.oid = t.relnamespace "
                "WHERE t.relkind IN ('v', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname !~ '^pg_' AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = "
                "'pg_class'::regclass AND d.objid = t.oid AND d.deptype = 'e')", (self.schema,))

    def already_there(self, exc: BaseException) -> bool:
        return getattr(exc, "sqlstate", None) == "42P07"

    def named(self, name: str) -> str:
        return '"%s"."%s"' % (self.schema.replace('"', '""'), name)

    def definition_text(self, kind: str, name: str) -> Optional[str]:
        if kind == "view":
            found = self.rows("/* vartrack: definition view */ SELECT pg_get_viewdef(c.oid, true) FROM pg_class c "
                              "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relname = %s "
                              "AND c.relkind = 'v'", (self.schema, name))
        else:                           # an overload is another function of the name: all of them are its text
            found = self.rows("/* vartrack: definition function */ SELECT pg_get_functiondef(p.oid) FROM pg_proc p "
                              "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = %s AND p.proname = %s "
                              "AND p.prokind = 'f' ORDER BY 1", (self.schema, name))
        return "\n".join(str(r[0]) for r in found) if found else None

    def drop_definition(self, kind: str, name: str) -> None:
        if kind == "view":
            self.execute(f"DROP VIEW IF EXISTS {self.named(name)}")
            return
        for row in self.rows("/* vartrack: functions */ SELECT p.oid::regprocedure::text FROM pg_proc p "
                             "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = %s AND p.proname = %s "
                             "AND p.prokind = 'f'", (self.schema, name)):
            self.execute(f"DROP FUNCTION {row[0]}")

    def rows_of(self, table: str) -> Optional[int]:
        schema, _, name = table.rpartition(".")
        found = self.rows("/* vartrack: rows */ SELECT t.reltuples::bigint FROM pg_class t JOIN pg_namespace n "
                          "ON n.oid = t.relnamespace WHERE n.nspname = %s AND t.relname = %s "
                          "AND t.relkind IN ('r', 'p')", (schema or self.schema, name))
        return int(found[0][0]) if found and found[0][0] is not None and int(found[0][0]) >= 0 else None

    def columns_changed(self, exc: BaseException) -> bool:
        return getattr(exc, "sqlstate", None) == "42P16"

    def still_used(self, exc: BaseException) -> Optional[str]:
        if getattr(exc, "sqlstate", None) != "2BP01":
            return None
        diag = getattr(exc, "diag", None)
        return str(getattr(diag, "message_detail", None) or exc).replace("\n", "; ")

    @contextmanager
    def grouped(self) -> Iterator[None]:
        with self.conn.transaction():
            yield

    @contextmanager
    def attempt(self) -> Iterator[None]:
        with self.conn.transaction():              # inside the group, a savepoint
            yield

    def apply(self, migration: Migration, row: Any, check: Optional[Callable[[], None]] = None) -> None:
        if migration.transaction:
            with self.conn.transaction():
                self.execute(migration.sql)
                if check:
                    check()
                self.record(row())
        else:
            self.execute(migration.sql)
            if check:
                check()
            self.record(row())

    def failure(self, exc: Exception, elapsed: float) -> tuple[type[Exception], str]:
        if getattr(exc, "sqlstate", None) in _BUSY_SQLSTATES:
            return SqlBusy, errors.primary(exc)
        if getattr(self.conn, "broken", False) is True or getattr(self.conn, "closed", False) is True:
            return SqlUnreachable, self.said(exc)
        return SqlSyncError, self.told(exc)


class _MySql(_Engine):
    name, port = "mysql", 3306
    running: Optional[int] = None        # the server's id of the session a migration runs in

    def open(self) -> Any:
        import pymysql

        context = None
        if self.tls:
            context = ssl.create_default_context(cafile=self.settings.get("ssl_ca_path") or None)
            if self.unverified:
                context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        # MySQL has no time limit for a schema statement: the client stops waiting, and then ends the session.
        waits = max(self.statement_seconds, self.lock_seconds + 5)
        return pymysql.connect(**self.where(), database=self.database, autocommit=True, charset="utf8mb4",
                               ssl=context, read_timeout=waits, write_timeout=waits)

    def session(self) -> None:
        self.conn.select_db(self.database)               # a migration may have said USE
        for setting in ("lock_wait_timeout", "innodb_lock_wait_timeout"):
            self.execute(f"SET SESSION {setting} = %s", (int(self.lock_seconds),))

    def qualified(self) -> str:
        return "`%s`.`%s`" % (self.database.replace("`", "``"), self.table)

    def has_history(self) -> bool:
        return bool(self.rows("SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
                              (self.database, self.table)))

    def create_history(self) -> None:
        if self.has_history():
            return                        # IF NOT EXISTS would warn
        self.execute(f"CREATE TABLE IF NOT EXISTS {self.qualified()} (id varchar(255) PRIMARY KEY, "
                     "sha256 char(64) NOT NULL, sql_text mediumtext NOT NULL, commit_sha varchar(64) NOT NULL, "
                     "applied_at timestamp(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), duration_ms bigint NOT NULL, "
                     "rule varchar(255) NOT NULL, file varchar(1024) NOT NULL, "
                     "how varchar(16) NOT NULL DEFAULT 'ran', seen_sha256 char(64) NULL, seen_text mediumtext NULL) ENGINE=InnoDB")

    def scope(self) -> str:
        return self.database

    def shape_queries(self, kind: str) -> list[tuple[str, tuple]]:
        args = (self.database, self.table)
        base = ("JOIN information_schema.tables t ON t.table_schema = {a}.table_schema AND t.table_name = "
                "{a}.table_name WHERE {a}.table_schema = %s AND t.table_type = 'BASE TABLE' AND {a}.table_name <> %s")
        if kind == "tables":
            return [("/* vartrack: tables */ SELECT t.table_name FROM information_schema.tables t "
                     "WHERE t.table_schema = %s AND t.table_type = 'BASE TABLE' AND t.table_name <> %s", args)]
        if kind == "columns":
            return [("/* vartrack: columns */ SELECT c.table_name, c.column_name, c.column_type, "
                     "c.is_nullable = 'YES', c.column_default FROM information_schema.columns c "
                     + base.format(a="c"), args)]
        if kind == "indexes":
            # The primary key is a constraint. A unique index is an index, as MySQL says it.
            return [("/* vartrack: indexes */ SELECT s.table_name, CONCAT(s.table_name, '.', s.index_name), "
                     "CONCAT(IF(MIN(s.non_unique) = 0, 'UNIQUE ', ''), MIN(s.index_type), ' (', "
                     "GROUP_CONCAT(s.column_name ORDER BY s.seq_in_index SEPARATOR ', '), ')'), 1 "
                     "FROM information_schema.statistics s " + base.format(a="s")
                     + " AND s.index_name <> 'PRIMARY' GROUP BY s.table_name, s.index_name", args)]
        keys = ("/* vartrack: constraints */ SELECT k.table_name, k.constraint_name, "
                "CONCAT(IF(MIN(k.referenced_table_name) IS NULL, 'PRIMARY KEY', 'FOREIGN KEY'), ' (', "
                "GROUP_CONCAT(k.column_name ORDER BY k.ordinal_position SEPARATOR ', '), ')', "
                "IFNULL(CONCAT(' REFERENCES ', MIN(k.referenced_table_name), ' (', "
                "GROUP_CONCAT(k.referenced_column_name ORDER BY k.ordinal_position SEPARATOR ', '), ')'), '')) "
                "FROM information_schema.key_column_usage k " + base.format(a="k")
                + " AND (k.constraint_name = 'PRIMARY' OR k.referenced_table_name IS NOT NULL) "
                "GROUP BY k.table_name, k.constraint_name")
        checks = ("/* vartrack: checks */ SELECT k.table_name, k.constraint_name, CONCAT('CHECK ', c.check_clause) "
                  "FROM information_schema.table_constraints k "
                  "JOIN information_schema.check_constraints c ON c.constraint_schema = k.constraint_schema "
                  "AND c.constraint_name = k.constraint_name " + base.format(a="k")
                  + " AND k.constraint_type = 'CHECK'")
        return [(keys, args), (checks, args)]

    @contextmanager
    def locked(self) -> Iterator[None]:
        # MySQL's named locks are the server's, so the name says which database.
        name = f"vartrack:{self.database}.{self.table}"
        if len(name) > 64:                                 # MySQL's limit
            name = "vartrack:" + hashlib.sha256(name.encode()).hexdigest()[:40]
        if self.rows("SELECT GET_LOCK(%s, %s)", (name, int(self.lock_seconds)))[0][0] != 1:
            raise SqlBusy(f"another sync holds the lock {name}")
        try:
            yield
        finally:
            try:
                self.rows("SELECT RELEASE_LOCK(%s)", (name,))
            except Exception:
                self.close()

    def view_query(self) -> tuple[str, tuple]:
        return "/* vartrack: views */ SELECT table_name FROM information_schema.views WHERE table_schema = %s", \
            (self.database,)

    def already_there(self, exc: BaseException) -> bool:
        return bool(exc.args) and exc.args[0] == 1050

    def named(self, name: str) -> str:
        return "`%s`.`%s`" % (self.database.replace("`", "``"), name)

    def definition_text(self, kind: str, name: str) -> Optional[str]:
        if kind != "view":
            return None                   # MySQL has no definitions but views
        found = self.rows("/* vartrack: definition view */ SELECT view_definition FROM information_schema.views "
                          "WHERE table_schema = %s AND table_name = %s", (self.database, name))
        return str(found[0][0]) if found else None

    def drop_definition(self, kind: str, name: str) -> None:
        self.execute(f"DROP VIEW IF EXISTS {self.named(name)}")

    def rows_of(self, table: str) -> Optional[int]:
        schema, _, name = table.rpartition(".")
        found = self.rows("/* vartrack: rows */ SELECT table_rows FROM information_schema.tables "
                          "WHERE table_schema = %s AND table_name = %s", (schema or self.database, name))
        return int(found[0][0]) if found and found[0][0] is not None else None

    def apply(self, migration: Migration, row: Any, check: Optional[Callable[[], None]] = None) -> None:
        # One statement. A change of data commits with its row; a schema statement commits by itself, before it.
        self.running = self.conn.thread_id()         # kept: the connection may be gone when it is needed
        self.conn.begin()
        try:
            self.execute(migration.sql)
            if check:
                check()
            self.record(row())
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise

    def failure(self, exc: Exception, elapsed: float) -> tuple[type[Exception], str]:
        errno = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        if errno in _BUSY_ERRNOS:
            return SqlBusy, errors.primary(exc)
        if errno in _LOST_ERRNOS:
            if elapsed >= self.statement_seconds:
                self.end_session()
                return SqlSyncError, f"ran longer than statement_timeout ({self.statement_seconds}s)"
            return SqlUnreachable, self.said(exc)
        return SqlSyncError, self.told(exc)

    def end_session(self) -> None:
        """Stop the statement this client gave up on: the server goes on with it otherwise."""
        try:
            self.close()
            self.connect()
            self.execute("KILL %s", (self.running,))
        except Exception as exc:
            logger.warning("sql: the statement that ran too long could not be stopped: %s", self.said(exc))


# ── The sink ──────────────────────────────────────────────────────────────────

class SqlSchemaSink(BaseSink):
    """A SQL database's migrations."""

    object_name = "database"
    can_restore = False                  # a migration that ran is not undone

    def __init__(self, *, settings: Any, rule_config: dict | None = None, tenant_id: str = "default",
                 **_kwargs: Any) -> None:
        engine = str(settings.get("engine") or "")
        if engine not in _ENGINES:
            raise ValueError(f"sql datasource {settings.name}: engine must be postgres or mysql")
        if (rule_config or {}).get("update_strategy", STRATEGY) != STRATEGY:
            raise ValueError(f"sql datasource {settings.name}: the rule's update_strategy can only be {STRATEGY}")
        if not _IDENTIFIER.match(str(settings.get("history_table") or "vartrack_schema_history")):
            raise ValueError(f"sql datasource {settings.name}: history_table must be a plain table name")
        self._settings = settings
        self._rule = rule_config or {}
        self._tenant_id = tenant_id
        self._fingerprints = settings.get("schema_fingerprint", True) is not False
        self._engine = _Postgres if engine == "postgres" else _MySql
        self._engines: dict[str, _Engine] = {}              # {database: its connection}
        self._others: list[Any] = []                        # the sinks of other rules this one read, to close

    def refuse_secrets(self, secret_fields: Collection[str], file_path: str) -> None:
        # A migration is recorded in the database, and compared with Git, by its text.
        if secret_fields:
            raise SchemaFileError(f"{file_path}: a database schema file holds no @secret value "
                                  f"({', '.join(sorted(secret_fields))})")

    def _for(self, env: str) -> _Engine:
        """The connection to the database a sync of *env* changes."""
        try:
            database = database_of(self._settings, self._rule, self._tenant_id, env)
        except ValueError as exc:
            raise SqlSyncError(str(exc)) from exc
        if not database:
            raise SqlSyncError("the datasource names no database, and the rule has no destination_template")
        if database not in self._engines:
            self._engines[database] = self._engine(self._settings, database)
        return self._engines[database]

    # ── What a sync would do ─────────────────────────────────────────────────

    @staticmethod
    def _definitions(data: Any) -> list[Definition]:
        try:
            return sql_definitions.parse(data)
        except sql_definitions.DefinitionsError as exc:
            raise SchemaFileError(str(exc)) from exc

    def _build(self, db: _Engine, migrations: list[Migration], file_path: str, env: str,
               definitions: Optional[list[Definition]] = None) -> _Plan:
        had_history = db.has_history()
        records = db.records()
        plan = _Plan([], [], [], 0)
        for definition in definitions or []:
            if definition.kind == "function" and db.name != "postgres":
                plan.problems.append(f"definitions.{definition.name}: a function definition is for Postgres: MySQL "
                                     f"has views only")
        taken = {name for name in records if name != _FINGERPRINT and not sql_definitions.is_definition(name)}
        plan.first_run = not taken
        adopted = self._adoption(db, migrations, env, had_history, taken, plan)
        for migration in migrations:
            record = records.get(migration.id)
            if migration in adopted:
                continue
            if record is None:
                why = problem_of(migration, db.name)
                if why:
                    plan.problems.append(why)
                plan.pending.append(migration)
            elif record["sha256"] != migration.sha256:
                other = f" (by {record['file']})" if record["file"] != file_path else ""
                plan.problems.append(f"applied migration {migration.id} was edited{other}: an applied migration is "
                                     f"never run again, so write the change as a new one")
            else:
                plan.unchanged += 1
        here = {m.id for m in migrations}
        for name, record in sorted(records.items()):
            if record["file"] == file_path and name not in here and not sql_definitions.is_definition(name):
                plan.reports.append(f"migration {name} was removed from Git, and stays applied")
        self._foresee(db, plan)
        plan.reports.extend(self._lock_warnings(db, plan.pending))
        by_hand = self._changed_by_hand(db, records)
        if by_hand:
            plan.reports.append(_CHANGED_BY_HAND + sql_shape.summary(by_hand))
        return plan

    def _lock_warnings(self, db: _Engine, pending: list[Migration]) -> list[str]:
        """What the migrations to run do to a table the database holds many rows of. Only said, never a stop."""
        settings = self._settings
        threshold = int(settings.get("large_table_rows") or sql_warnings.DEFAULT_LARGE_TABLE_ROWS)
        said: list[str] = []
        sizes: dict[str, Optional[int]] = {}
        for migration in pending:
            for table, what in sql_warnings.findings(migration.sql, db.name):
                if table not in sizes:
                    try:
                        sizes[table] = db.rows_of(table)
                    except Exception:
                        sizes[table] = None          # a warning is never a reason to fail
                rows = sizes[table]
                if rows is not None and rows >= threshold:
                    said.append(sql_warnings.warning(migration.id, table, what, rows))
        return said

    def _adoption(self, db: _Engine, migrations: list[Migration], env: str, had_history: bool, taken: set[str],
                  plan: _Plan) -> list[Migration]:
        """The migrations a live database already has, from the rule's adopt for *env*; [] when there is nothing to
        adopt. A database that holds tables and no varTrack history is refused until the rule names them."""
        wanted = (self._rule.get("adopt") or {}).get(env)
        if taken:
            if wanted:
                plan.reports.append("adopt is done: it can be removed from the rule")
            return []
        if not wanted and (had_history or not self._fingerprints):
            return []
        shape = db.shape()
        if not wanted:
            count = len(shape["tables"])
            if count:
                plan.problems.append(
                    f"the database {db.database} already holds {count} table{'s' if count != 1 else ''} and no "
                    f"varTrack history: to take it over, add to the rule in config.cue adopt: {{{env}: "
                    f'{{through: "<the last migration it already has>", shape: "{sql_shape.digest(shape)}"}}}}')
            return []
        live = sql_shape.digest(shape)
        if live != wanted.get("shape"):
            plan.problems.append(f"the database {db.database} changed since adopt was written: its shape is now {live}")
            return []
        ids = [m.id for m in migrations]
        if wanted.get("through") not in ids:
            plan.problems.append(f"adopt names {wanted.get('through')} for {env}, which is not a migration of the file")
            return []
        adopted = migrations[:ids.index(wanted["through"]) + 1]
        views = db.views() if any(k == "views" for m in adopted for k, _n, _w in m.said()) else set()
        for migration in adopted:
            for kind, name, there in migration.said():
                if (sql_shape.find(shape, views, kind, name) is not None) != there:
                    plan.problems.append(f"migration {migration.id} is adopted, and {sql_shape.word(kind)} {name} is "
                                         f"{'not there' if there else 'still there'}")
        plan.adopt = adopted
        return adopted

    def _foresee(self, db: _Engine, plan: _Plan) -> None:
        """For the dry run and the refusal: what each step that names what it leaves finds in the database now. Only
        the first step can be known; what an earlier one changes is not."""
        for migration in plan.pending:
            if not migration.said():
                continue
            try:
                found = self._judge(db, migration)
            except _CheckFailed as exc:
                plan.problems.append(f"migration {migration.id} is {exc}")
                return
            if found is None:
                return
            plan.found[migration.id] = found

    def _judge(self, db: _Engine, migration: Migration) -> Optional[str]:
        """None when the step has to run; what is already there when it was done (by hand, or by another tool)."""
        items = migration.said()
        if not items:
            return None
        shape = db.shape()
        views = db.views() if any(kind == "views" for kind, _n, _w in items) else set()
        states = []
        for kind, name, there in items:
            entry = sql_shape.find(shape, views, kind, name)
            if kind == "indexes" and entry is not None and entry.get("valid") is False:
                raise _CheckFailed(f"half done: index {name} is there and not valid: drop it by hand, then sync again")
            states.append((kind, name, there, (entry is not None) == there))
        if not any(done for *_x, done in states):
            return None
        if all(done for *_x, done in states):
            return ", ".join(f"{sql_shape.word(kind)} {name} is already {'there' if there else 'gone'}"
                             for kind, name, there, _done in states)
        said = ", ".join(f"{sql_shape.word(kind)} {name} is {'there' if is_there else 'not there'}"
                         for kind, name, there, done in states for is_there in [there == done])
        raise _CheckFailed(f"half done: {said}: finish it by hand, or split it")

    def _checker(self, db: _Engine, migration: Migration) -> Optional[Callable[[], None]]:
        """What the step must have left when it ran, checked before it is recorded."""
        items = migration.said()
        if not items:
            return None

        def check() -> None:
            shape = db.shape()
            views = db.views() if any(kind == "views" for kind, _n, _w in items) else set()
            for kind, name, there in items:
                entry = sql_shape.find(shape, views, kind, name)
                word = sql_shape.word(kind)
                if there and entry is None:
                    raise _CheckFailed(f"{word} {name} is not there after it ran")
                if not there and entry is not None:
                    raise _CheckFailed(f"{word} {name} is still there after it ran")
                if there and kind == "indexes" and entry is not None and entry.get("valid") is False:
                    raise _CheckFailed(f"index {name} is not valid after it ran")

        return check

    def _changed_by_hand(self, db: _Engine, records: dict[str, dict]) -> list[tuple[str, str]]:
        """What is in the database and was not left by the last sync, one (name, why) for each object."""
        if not self._fingerprints or _FINGERPRINT not in records:
            return []
        kept = sql_shape.parse(records[_FINGERPRINT]["sql"])
        if kept is None:
            return []                  # a row an older release kept: a hash, with nothing to compare with
        return sql_shape.diff(kept, db.shape())

    def history(self, env: str, limit: int = 200) -> dict[str, Any]:
        """The rows of the history table of *env*, newest first (BaseSink.history)."""
        db = self._for(env)
        db.connect()
        found, total, shape = db.history_rows(limit)
        rows = []
        for record_id, sha, head, commit, applied, took, file_path, how in found:
            definition = sql_definitions.is_definition(record_id)
            rows.append({
                "id": record_id, "kind": "definition" if definition else "migration",
                "label": (f"{sql_definitions.kind_of(head)} {sql_definitions.name_of(record_id)}" if definition
                          else record_id),
                "how": how, "commit": commit, "appliedAt": _when(applied), "tookMs": int(took or 0),
                "file": file_path, "sha256": str(sha).strip(),
            })
        return {"rows": rows, "total": total,
                "shape": None if shape is None else {"commit": shape[0], "appliedAt": _when(shape[1])}}

    def contents(self, env: str) -> dict[str, str]:
        """The history and the shape of the database of *env*, one entry for each object."""
        db = self._for(env)
        db.connect()
        out: dict[str, str] = {}
        for record_id, row in db.records().items():
            if record_id == _FINGERPRINT:
                continue
            how = f", {row['how']}" if row.get("how") and row["how"] != "ran" else ""
            what = (f"{sql_definitions.kind_of(row['sql'])} {sql_definitions.name_of(record_id)}"
                    if sql_definitions.is_definition(record_id) else f"migration {record_id}")
            out[what] = f"sha256 {row['sha256'][:12]}{how}"
        shape = db.shape()
        for name in shape["tables"]:
            out[f"table {name}"] = ""
        for name, column in shape["columns"].items():
            default = "" if column["default"] is None else f" default {column['default']}"
            out[f"column {name}"] = f"{column['type']}{'' if column['null'] else ' not null'}{default}"
        for name, index in shape["indexes"].items():
            out[f"index {name}"] = f"on {index['table']}: {index['def']}"
        for name, constraint in shape["constraints"].items():
            out[f"constraint {name}"] = constraint["def"]
        return out

    # ── Waiting for another environment ──────────────────────────────────────

    def _before(self, after: str) -> _Engine:
        """The database *after* names: an environment of this rule, or of the one other rule of the tenant that reads
        the same repository and file."""
        from app.pipeline import schema_rules
        from app.pipeline.sinks import create_sink

        try:
            other_rule = schema_rules.waited_for(self._rule, self._tenant_id, after)
        except ValueError as exc:
            raise SqlSyncError(str(exc)) from exc
        if other_rule is None:
            return self._for(after)
        other = create_sink(datasource=other_rule["datasource"], rule_config=other_rule, tenant_id=self._tenant_id)
        if not isinstance(other, SqlSchemaSink):
            raise SqlSyncError(f"after names {after}, which is not a sql database")
        self._others.append(other)
        return other._for(after)

    def _waiting(self, db: _Engine, pending: list[Migration], steps: list[_Step], env: str) -> str:
        """Why this sync holds back: what it would apply, and the environment its rule says to wait for does not have
        yet, with the same sha256. "" when nothing holds it."""
        after = (self._rule.get("after") or {}).get(env)
        if not after:
            return ""
        theirs = self._before(after)
        theirs.connect()
        records = theirs.records()
        lacks = []
        wanted = [(m.id, m.sha256, f"migration {m.id}") for m in pending]
        wanted += [(s.definition.id, s.definition.sha256, f"{s.kind} {s.name}") for s in steps
                   if s.definition is not None]
        for record_id, sha, what in wanted:
            held = records.get(record_id)
            if held is None:
                lacks.append(f"{what} is not applied there yet" if what.startswith("migration")
                             else f"{what} is not made there yet")
            elif held["sha256"] != sha:
                lacks.append(f"{what} is not the same there")
        if not lacks:
            return ""
        more = f" and {len(lacks) - 3} more" if len(lacks) > 3 else ""
        return f"waiting for {after}: {'; '.join(lacks[:3])}{more}"

    # ── Definitions ──────────────────────────────────────────────────────────

    @staticmethod
    def _text_sha(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _definition_steps(self, db: _Engine, definitions: list[Definition], records: dict[str, dict],
                          file_path: str, reports: list[str]) -> list[_Step]:
        """What to do about the definitions now: each one that is new, gone from the database, changed in Git, or (with
        self_heal) changed by hand; then, with prune, each one that Git no longer has."""
        rows = {name: row for name, row in records.items() if sql_definitions.is_definition(name)}
        seen = db.seen_hashes() if rows else {}
        heal = bool(self._rule.get("self_heal"))
        steps: list[_Step] = []
        for d in definitions:
            row, live = rows.get(d.id), db.definition_text(d.kind, d.name)
            if live is None:
                steps.append(_Step("create", d.kind, d.name, d))
            elif row is None or row["sha256"] != d.sha256:
                steps.append(_Step("replace", d.kind, d.name, d))
            elif heal and self._text_sha(live) != seen.get(d.id):
                steps.append(_Step("replace", d.kind, d.name, d))
        wanted = {d.id for d in definitions}
        prune = extract_prune_config(self._rule)
        for record_id in sorted((r for r in rows if r not in wanted and rows[r]["file"] == file_path), reverse=True):
            name = sql_definitions.name_of(record_id)
            if prune.enabled and not any(fnmatch.fnmatch(name, p) for p in prune.protection):
                steps.append(_Step("drop", sql_definitions.kind_of(rows[record_id]["sql"]), name))
            else:
                reports.append(f"definition {name} was removed from Git, and stays")
        return steps

    def _define(self, db: _Engine, steps: list[_Step], definitions: list[Definition], commit: str, rule: str,
                file_path: str, done: list[str]) -> None:
        """Make each step, and record it. On Postgres this is one transaction, so a failure leaves none of it; on MySQL
        each step stands, and *done* names those that were made."""
        made: set[str] = set()
        drops = [s for s in steps if s.verb == "drop"]
        try:
            with db.grouped():
                for step in steps:
                    if step.verb == "drop" or step.name in made:
                        continue
                    self._make(db, step, definitions, commit, rule, file_path, made, done)
                self._drop(db, drops, done)
        except Exception:
            if db.groups:
                done.clear()                   # nothing of it was kept
            raise

    def _make(self, db: _Engine, step: _Step, definitions: list[Definition], commit: str, rule: str, file_path: str,
              made: set[str], done: list[str]) -> None:
        definition = step.definition
        assert definition is not None
        try:
            with db.attempt():
                db.make(definition)
        except Exception as exc:
            if definition.kind != "view" or not db.columns_changed(exc):
                raise
            # A view whose columns differ is dropped and made again, with what uses it, in the same transaction.
            self._make_again(db, definition, definitions, commit, rule, file_path, made, done)
            return
        db.keep_definition(definition, commit, rule, file_path)
        made.add(definition.name)
        done.append(step.label)

    def _make_again(self, db: _Engine, definition: Definition, definitions: list[Definition], commit: str, rule: str,
                    file_path: str, made: set[str], done: list[str]) -> None:
        users = sql_definitions.dependents(definitions, definition.name)
        for user in reversed(users):
            db.drop_definition(user.kind, user.name)
        try:
            with db.attempt():
                db.drop_definition("view", definition.name)
        except Exception as exc:
            said = db.still_used(exc)
            if said is None:
                raise
            raise _DefinitionFailed(f"definition {definition.name} changes its columns, so it is dropped and made "
                                    f"again, and something that is not a definition depends on it: {said}") from exc
        for each in [definition, *users]:
            db.make(each)
            db.keep_definition(each, commit, rule, file_path)
            made.add(each.name)
        done.append(f"replace view {definition.name}" + (f" (and {', '.join(u.name for u in users)}, which use it)"
                                                         if users else ""))

    def _drop(self, db: _Engine, drops: list[_Step], done: list[str]) -> None:
        """Drop what Git no longer has. One that another still needs is tried again after the others; what stays
        needed fails the sync, naming it."""
        waiting = list(drops)
        while waiting:
            later: list[_Step] = []
            said = ""
            for step in waiting:
                try:
                    with db.attempt():
                        db.drop_definition(step.kind, step.name)
                except Exception as exc:
                    said = db.still_used(exc) or ""
                    if not said:
                        raise
                    later.append(step)
                    continue
                db.forget(sql_definitions.PREFIX + step.name)
                done.append(step.label)
            if len(later) == len(waiting):
                raise _DefinitionFailed(f"{later[0].kind} {later[0].name} is not in Git, and something still depends "
                                        f"on it, so it is not dropped: {said}")
            waiting = later

    def plan(self, data: Any, env: str, file_path: str) -> dict[str, Any]:
        """What a sync of the file would do, with nothing changed: the dry run."""
        migrations = parse(data)
        definitions = self._definitions(data)
        db = self._for(env)
        db.connect()
        plan = self._build(db, migrations, file_path, env, definitions)
        lines = []
        if plan.adopt:
            lines.append(self._adopt_line("adopt", plan.adopt))
        lines += [f"record migration {m.id} as found" if m.id in plan.found else f"apply migration {m.id}"
                  for m in plan.pending]
        steps = self._definition_steps(db, definitions, db.records(), file_path, plan.reports)
        lines += [s.label for s in steps]
        waiting = self._waiting(db, plan.pending, steps, env) if (plan.pending or steps) else ""
        if waiting:
            lines.append(waiting)
        return {"plan": lines, "problems": plan.problems, "reports": plan.reports, "unchanged": plan.unchanged,
                **({"waiting": waiting} if waiting else {})}

    @staticmethod
    def _adopt_line(verb: str, migrations: list[Migration]) -> str:
        if len(migrations) == 1:
            return f"{verb} migration {migrations[0].id}"
        return f"{verb} migrations {migrations[0].id} to {migrations[-1].id}"

    # ── Sync ─────────────────────────────────────────────────────────────────

    def _write(self, *, flat_data: dict[str, str], sync_mode: Any, datasource: str, env: str, repo: str,
               branch: str, commit_sha: str, file_path: str, labels: Any, total_sources: int,
               data: Any = None, source_text: str = "") -> dict[str, Any]:
        migrations = parse(data)
        definitions = self._definitions(data)
        rule = f"{self._rule.get('platform')}/{datasource}"
        db = self._for(env)
        db.connect()
        applied: list[str] = []
        defined: list[str] = []                 # what the definitions did
        events: list[dict[str, str]] = []       # what the UI's event list says of this sync
        handled: list[str] = []                 # applied, or found
        kept_found = False                      # a step found done is what the database is now, as one run is
        notes: list[str] = []
        plan: Optional[_Plan] = None
        started = time.monotonic()
        kind: Optional[type[Exception]] = None
        why = ""
        try:
            db.session()
            with db.locked():
                plan = self._build(db, migrations, file_path, env, definitions)
                if plan.problems:
                    raise SqlSyncError("; ".join(plan.problems))
                waiting = self._waiting(db, plan.pending, self._definition_steps(
                    db, definitions, db.records(), file_path, []), env) if self._rule.get("after") else ""
                if waiting:
                    return {"written": 0, "unchanged": plan.unchanged, "strategy": STRATEGY, "waiting": waiting,
                            "note": "; ".join([waiting, *plan.reports])}
                db.create_history()
                for migration in plan.adopt:
                    db.record(partial_row(migration, commit_sha, time.monotonic(), rule, file_path, "adopted")())
                if plan.adopt:
                    notes.append(self._adopt_line("adopted", plan.adopt))
                    events.append({"reason": "DatabaseAdopted",
                                   "message": f"{self._adopt_line('adopted', plan.adopt)} of {db.database}"})
                    logger.info("sql: %s adopted", self._adopt_line("", plan.adopt).strip())
                for migration in plan.pending:
                    started = time.monotonic()
                    db.session()
                    found = self._judge(db, migration)
                    if found is not None:
                        db.record(partial_row(migration, commit_sha, started, rule, file_path, "found")())
                        kept_found = True
                        notes.append(f"found migration {migration.id}: {found}")
                        events.append({"reason": "MigrationFound", "message": f"migration {migration.id}: {found}"})
                    else:
                        db.apply(migration, partial_row(migration, commit_sha, started, rule, file_path),
                                 self._checker(db, migration))
                        applied.append(migration.id)
                        notes.append(f"applied migration {migration.id}")
                        logger.info("sql: migration %s applied", migration.id)
                    handled.append(migration.id)
                # After the migrations, which may have moved a view out of the way, and read again for that reason.
                steps = self._definition_steps(db, definitions, db.records(), file_path, plan.reports)
                if steps:
                    db.session()
                    started = time.monotonic()
                    self._define(db, steps, definitions, commit_sha, rule, file_path, defined)
                    notes += [f"{_PAST[s.split(' ', 1)[0]]} {s.split(' ', 1)[1]}" for s in defined]
                    events += [{"reason": "DefinitionDropped" if s.startswith("drop ") else "DefinitionChanged",
                                "message": f"{_PAST[s.split(' ', 1)[0]]} {s.split(' ', 1)[1]} in {db.database}"}
                               for s in defined]
                    logger.info("sql: definitions %s", "; ".join(defined))
                # Kept after a sync that changed something, so that one that changes nothing keeps reporting.
                if self._fingerprints and (applied or kept_found or self._unkept(db.records())):
                    db.keep_fingerprint(db.shape(), commit_sha, rule)
        except (SqlSyncError, SqlBusy, SqlUnreachable):
            raise
        except _CheckFailed as exc:
            kind, why = SqlSyncError, str(exc)
            if defined:
                why += f"; already made: {', '.join(defined)}"
        except Exception as exc:
            kind, why = db.failure(exc, time.monotonic() - started)
            if defined:
                why += f"; already made: {', '.join(defined)}"
            if plan is not None and plan.first_run and not handled and not plan.adopt and db.already_there(exc):
                why += ": this database already has it: if it is live, take it over with adopt"
        if kind is not None:
            raise kind(self._stopped(why, plan, handled))

        assert plan is not None          # no failure, so the sync got as far as reading the history
        return {"written": len(applied) + len(defined), "unchanged": plan.unchanged, "strategy": STRATEGY,
                **({"events": events} if events else {}),
                "note": "; ".join(notes + plan.reports)}

    @staticmethod
    def _unkept(records: dict[str, dict]) -> bool:
        """No shape is kept yet: there is no row, or it is an older release's, which holds a hash alone."""
        return _FINGERPRINT not in records or sql_shape.parse(records[_FINGERPRINT]["sql"]) is None

    @staticmethod
    def _stopped(why: str, plan: Optional[_Plan], applied: list[str]) -> str:
        if plan is None or len(applied) >= len(plan.pending):
            return why
        return (f"applied {len(applied)} of {len(plan.pending)}, failed at {plan.pending[len(applied)].id}: {why}; "
                f"applied migrations stay applied, each recorded in the history table")

    # ── Drift ────────────────────────────────────────────────────────────────

    def read_values(self, keys: Collection[str], datasource: str, env: str) -> dict[str, str]:
        """The keys of the file as the history table has them: the SQL of each applied migration."""
        if not keys:
            return {}
        try:
            db = self._for(env)
            db.connect()
            records = db.records()
        except Exception as exc:
            return self._read_failed(exc, "SqlSchemaSink.read_values")
        out: dict[str, str] = {}
        for key in keys:
            parts = key.split(".")
            if parts[0] == "definitions" and len(parts) > 2 and sql_definitions.PREFIX + parts[1] in records:
                # What Git said last time: a definition changed by hand is a pair of unmanaged, and self_heal makes it
                # again at the next sync. uses says the order, which the database does not hold.
                row = records[sql_definitions.PREFIX + parts[1]]
                out[key] = row["sql"] if parts[2] in sql_definitions.KINDS and len(parts) == 3 else UNREADABLE
                continue
            if len(parts) < 3 or parts[0] != "migrations" or parts[1] not in records:
                continue
            # transaction, destructive, leaves and removes say how to run it and what it does: the database holds none.
            out[key] = records[parts[1]]["sql"] if parts[2:] == ["sql"] else UNREADABLE
        return out

    def unmanaged(self, env: str, keys: Collection[str] = ()) -> list[tuple[str, str]]:
        db = self._for(env)
        db.connect()
        records = db.records()
        found = self._changed_by_hand(db, records)
        return found + self._definitions_by_hand(db, records, keys)

    def _definitions_by_hand(self, db: _Engine, records: dict[str, dict], keys: Collection[str]) -> list[tuple[str, str]]:
        """Each definition of the file whose text in the database is not what varTrack made: (name, why)."""
        names = sorted({k.split(".")[1] for k in keys if k.startswith("definitions.") and k.count(".") >= 2})
        rows = {sql_definitions.name_of(r): v for r, v in records.items() if sql_definitions.is_definition(r)}
        names = [n for n in names if n in rows]
        self.changed_definitions = {}
        if not names:
            return []
        seen = db.seen_hashes()
        found = []
        for name in names:
            kind = sql_definitions.kind_of(rows[name]["sql"])
            live = db.definition_text(kind, name)
            if live is None:
                found.append((name, f"{kind} was dropped outside varTrack"))
            elif self._text_sha(live) != seen.get(sql_definitions.PREFIX + name):
                found.append((name, f"{kind} changed outside varTrack"))
            else:
                continue
            self.changed_definitions[name] = kind
        return found

    def definition_change(self, env: str, name: str) -> Optional[dict[str, Any]]:
        """What a definition of *env* was when varTrack made it, and is now (BaseSink.definition_change)."""
        db = self._for(env)
        db.connect()
        row = db.definition_row(sql_definitions.PREFIX + name)
        if row is None:
            return None
        git, made = row
        kind = sql_definitions.kind_of(git)
        live = db.definition_text(kind, name)
        made = made or ""
        state = "dropped" if live is None else "same" if self._text_sha(live) == self._text_sha(made) else "changed"
        cap = _DEFINITION_CAP
        return {"kind": kind, "state": state, "git": git[:cap], "madeAs": made[:cap], "now": None if live is None else live[:cap],
                "truncated": any(len(text) > cap for text in (git, made, live or "")),
                "selfHeal": bool(self._rule.get("self_heal"))}

    def close(self) -> None:
        for db in self._engines.values():
            db.close()
        for other in self._others:
            other.close()


def partial_row(migration: Migration, commit: str, started: float, rule: str, file_path: str, how: str = "ran"):
    """The history row of *migration*, made after it ran so that it says how long that took. A row for a step that was
    adopted or found took no time."""
    def row() -> tuple:
        took = 0 if how != "ran" else int((time.monotonic() - started) * 1000)
        return (migration.id, migration.sha256, migration.sql, commit, took, rule, file_path, how)

    return row

"""
app/pipeline/sinks/sql.py
─────────────────────────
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

import hashlib
import logging
import re
import ssl
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Optional

from app.pipeline.sinks import sql_shape, sql_text
from app.pipeline.sinks.base import UNREADABLE, BaseSink
from app.pipeline.sinks.key_formatter import resolve_destination

logger = logging.getLogger(__name__)

STRATEGY = "STRATEGY_SCHEMA"
_ENGINES = ("postgres", "mysql")
_MIGRATION_ID = re.compile(r"^[0-9]{4}_[a-z0-9_]+$")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_FINGERPRINT = "_fingerprint"                  # its row in the history table; no migration id starts with "_"
_STATEMENT_SECONDS = 240                       # below Celery's soft limit
_LOCK_SECONDS = 10
_ENDS_A_TRANSACTION = ("begin", "start", "commit", "rollback", "abort")
# What says "not now" rather than "not this": lock not available, deadlock, serialization.
_BUSY_SQLSTATES = ("55P03", "40P01", "40001")
_BUSY_ERRNOS = (1205, 1213)
_LOST_ERRNOS = (2003, 2006, 2013)
_CHANGED_BY_HAND = "changed outside varTrack since the last sync: "
_HISTORY_COLUMNS = (            # added to a history table an older release made; Old rows read as how = 'ran'
    ("how", "varchar(16) NOT NULL DEFAULT 'ran'"),
    ("seen_sha256", "char(64) NULL"),
)


class SchemaFileError(ValueError):
    """The file is not a SQL schema file."""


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

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def _bool(value: Any, where: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise SchemaFileError(f"{where} must be true or false")


def parse(data: Any) -> list[Migration]:
    """The migrations of a schema file, in the order they run. Raises SchemaFileError for anything the sink would
    have to guess about or leave out."""
    if not isinstance(data, dict):
        raise SchemaFileError("the file must hold a migrations section")
    unknown = sorted(str(k) for k in data if k != "migrations")
    if unknown:
        raise SchemaFileError(f"the file: unknown key {', '.join(unknown)} (known: migrations)")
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
        unknown = sorted(str(k) for k in block if k not in ("sql", "transaction", "destructive"))
        if unknown:
            raise SchemaFileError(f"{where}: unknown key {', '.join(unknown)} (known: sql, transaction, destructive)")
        sql = block.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            raise SchemaFileError(f"{where}.sql is required")
        # destructive is the reviewer's word that the SQL may drop something; the file's CUE schema enforces it.
        _bool(block.get("destructive", False), f"{where}.destructive")
        out.append(Migration(str(name), sql, _bool(block.get("transaction", True), f"{where}.transaction")))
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


@dataclass
class _Plan:
    pending: list[Migration]
    problems: list[str]
    reports: list[str]
    unchanged: int


# ── The two engines ───────────────────────────────────────────────────────────

class _Engine:
    """One connection, and what the two databases say differently."""

    name = ""
    port = 0
    if_missing = ""                      # what ADD COLUMN says where the server has IF NOT EXISTS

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
        found = self.rows(f"SELECT id, sha256, sql_text, file FROM {self.qualified()}")
        return {r[0]: {"sha256": r[1], "sql": r[2], "file": r[3]} for r in found}

    def record(self, row: tuple) -> None:
        """id, sha256, sql_text, commit_sha, duration_ms, rule, file."""
        self.execute(f"INSERT INTO {self.qualified()} (id, sha256, sql_text, commit_sha, duration_ms, rule, file) "
                     f"VALUES (%s, %s, %s, %s, %s, %s, %s)", row)

    def keep_fingerprint(self, shape: dict, commit: str, rule: str) -> None:
        """The shape as canonical JSON, in the row's sql_text; sha256 is the hash of that text."""
        self.execute(f"DELETE FROM {self.qualified()} WHERE id = %s", (_FINGERPRINT,))
        self.record((_FINGERPRINT, sql_shape.digest(shape), sql_shape.canonical(shape), commit, 0, rule, ""))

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
        return shape

    def upgrade_history(self) -> None:
        """Give a history table an older release made the columns this one reads and writes."""
        have = {str(r[0]).lower() for r in self.rows(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s",
            (self.scope(), self.table))}
        missing = [(name, kind) for name, kind in _HISTORY_COLUMNS if name not in have]
        if missing:
            adds = ", ".join(f"ADD COLUMN {self.if_missing}{name} {kind}" for name, kind in missing)
            self.execute(f"ALTER TABLE {self.qualified()} {adds}")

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

    def create_history(self) -> None:
        raise NotImplementedError

    def scope(self) -> str:
        """What information_schema calls the place of the history table."""
        raise NotImplementedError

    def shape_queries(self, kind: str) -> list[tuple[str, tuple]]:
        """(query, args) of the rows of one kind of object. Tables: (table). Columns: (table, name, type, nullable,
        default). Indexes: (table, name, definition, valid). Constraints: (table, name, definition)."""
        raise NotImplementedError

    @contextmanager
    def locked(self) -> Iterator[None]:
        raise NotImplementedError

    def apply(self, migration: Migration, row: Any) -> None:
        """Run *migration* and record row()."""
        raise NotImplementedError

    def failure(self, exc: Exception, elapsed: float) -> tuple[type[Exception], str]:
        raise NotImplementedError


class _Postgres(_Engine):
    name, port = "postgres", 5432
    if_missing = "IF NOT EXISTS "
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
                     "how varchar(16) NOT NULL DEFAULT 'ran', seen_sha256 char(64) NULL)")
        self.upgrade_history()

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

    def apply(self, migration: Migration, row: Any) -> None:
        if migration.transaction:
            with self.conn.transaction():
                self.execute(migration.sql)
                self.record(row())
        else:
            self.execute(migration.sql)
            self.record(row())

    def failure(self, exc: Exception, elapsed: float) -> tuple[type[Exception], str]:
        if getattr(exc, "sqlstate", None) in _BUSY_SQLSTATES:
            return SqlBusy, self.said(exc)
        if getattr(self.conn, "broken", False) is True or getattr(self.conn, "closed", False) is True:
            return SqlUnreachable, self.said(exc)
        return SqlSyncError, self.said(exc)


class _MySql(_Engine):
    name, port = "mysql", 3306
    if_missing = ""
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
            self.upgrade_history()
            return                        # IF NOT EXISTS would warn
        self.execute(f"CREATE TABLE IF NOT EXISTS {self.qualified()} (id varchar(255) PRIMARY KEY, "
                     "sha256 char(64) NOT NULL, sql_text mediumtext NOT NULL, commit_sha varchar(64) NOT NULL, "
                     "applied_at timestamp(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), duration_ms bigint NOT NULL, "
                     "rule varchar(255) NOT NULL, file varchar(1024) NOT NULL, "
                     "how varchar(16) NOT NULL DEFAULT 'ran', seen_sha256 char(64) NULL) ENGINE=InnoDB")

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

    def apply(self, migration: Migration, row: Any) -> None:
        # One statement. A change of data commits with its row; a schema statement commits by itself, before it.
        self.running = self.conn.thread_id()         # kept: the connection may be gone when it is needed
        self.conn.begin()
        try:
            self.execute(migration.sql)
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
            return SqlBusy, self.said(exc)
        if errno in _LOST_ERRNOS:
            if elapsed >= self.statement_seconds:
                self.end_session()
                return SqlSyncError, f"ran longer than statement_timeout ({self.statement_seconds}s)"
            return SqlUnreachable, self.said(exc)
        return SqlSyncError, self.said(exc)

    def end_session(self) -> None:
        """Stop the statement this client gave up on: the server goes on with it otherwise."""
        try:
            self.close()
            self.connect()
            self.execute("KILL %s", (self.running,))
        except Exception as exc:
            logger.warning("sql: the statement that ran too long could not be stopped: %s", self.said(exc))


# ── The sink ──────────────────────────────────────────────────────────────────

class SqlSink(BaseSink):
    """A SQL database's migrations."""

    object_name = "database"
    can_restore = False                  # a migration that ran is not undone

    def __init__(self, *, settings: Any, rule_config: dict | None = None, tenant_id: str = "default",
                 **_kwargs: Any) -> None:
        engine = str(settings.get("engine") or "")
        if engine not in _ENGINES:
            raise ValueError(f"sql datasource {settings.name}: engine must be postgres or mysql")
        if settings.get("update_strategy", STRATEGY) != STRATEGY:
            raise ValueError(f"sql datasource {settings.name}: update_strategy can only be {STRATEGY}")
        if not _IDENTIFIER.match(str(settings.get("history_table") or "vartrack_schema_history")):
            raise ValueError(f"sql datasource {settings.name}: history_table must be a plain table name")
        self._settings = settings
        self._rule = rule_config or {}
        self._tenant_id = tenant_id
        self._fingerprints = settings.get("schema_fingerprint", True) is not False
        self._engine = _Postgres if engine == "postgres" else _MySql
        self._engines: dict[str, _Engine] = {}              # {database: its connection}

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

    def _build(self, db: _Engine, migrations: list[Migration], file_path: str) -> _Plan:
        records = db.records()
        plan = _Plan([], [], [], 0)
        for migration in migrations:
            record = records.get(migration.id)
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
            if record["file"] == file_path and name not in here:
                plan.reports.append(f"migration {name} was removed from Git, and stays applied")
        by_hand = self._changed_by_hand(db, records)
        if by_hand:
            plan.reports.append(_CHANGED_BY_HAND + sql_shape.summary(by_hand))
        return plan

    def _changed_by_hand(self, db: _Engine, records: dict[str, dict]) -> list[tuple[str, str]]:
        """What is in the database and was not left by the last sync, one (name, why) for each object."""
        if not self._fingerprints or _FINGERPRINT not in records:
            return []
        kept = sql_shape.parse(records[_FINGERPRINT]["sql"])
        if kept is None:
            return []                  # a row an older release kept: a hash, with nothing to compare with
        return sql_shape.diff(kept, db.shape())

    def plan(self, data: Any, env: str, file_path: str) -> dict[str, Any]:
        """What a sync of the file would do, with nothing changed: the dry run."""
        migrations = parse(data)
        db = self._for(env)
        db.connect()
        plan = self._build(db, migrations, file_path)
        return {"plan": [f"apply migration {m.id}" for m in plan.pending], "problems": plan.problems,
                "reports": plan.reports, "unchanged": plan.unchanged}

    # ── Sync ─────────────────────────────────────────────────────────────────

    def _write(self, *, flat_data: dict[str, str], sync_mode: Any, datasource: str, env: str, repo: str,
               branch: str, commit_sha: str, file_path: str, labels: Any, total_sources: int,
               data: Any = None, source_text: str = "") -> dict[str, Any]:
        migrations = parse(data)
        rule = f"{self._rule.get('platform')}/{datasource}"
        db = self._for(env)
        db.connect()
        applied: list[str] = []
        plan: Optional[_Plan] = None
        started = time.monotonic()
        kind: Optional[type[Exception]] = None
        why = ""
        try:
            db.session()
            with db.locked():
                db.create_history()
                plan = self._build(db, migrations, file_path)
                if plan.problems:
                    raise SqlSyncError("; ".join(plan.problems))
                for migration in plan.pending:
                    started = time.monotonic()
                    db.session()
                    db.apply(migration, partial_row(migration, commit_sha, started, rule, file_path))
                    applied.append(migration.id)
                    logger.info("sql: migration %s applied", migration.id)
                # Kept after a sync that changed something, so that one that changes nothing keeps reporting.
                if self._fingerprints and (applied or self._unkept(db.records())):
                    db.keep_fingerprint(db.shape(), commit_sha, rule)
        except (SqlSyncError, SqlBusy, SqlUnreachable):
            raise
        except Exception as exc:
            kind, why = db.failure(exc, time.monotonic() - started)
        if kind is not None:
            raise kind(self._stopped(why, plan, applied))

        assert plan is not None          # no failure, so the sync got as far as reading the history
        said = [f"applied migration {name}" for name in applied] + plan.reports
        return {"written": len(applied), "unchanged": plan.unchanged, "strategy": STRATEGY, "note": "; ".join(said)}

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
            return self._read_failed(exc, "SqlSink.read_values")
        out: dict[str, str] = {}
        for key in keys:
            parts = key.split(".")
            if len(parts) != 3 or parts[0] != "migrations" or parts[1] not in records:
                continue
            # transaction and destructive say how to run it: the database holds neither.
            out[key] = records[parts[1]]["sql"] if parts[2] == "sql" else UNREADABLE
        return out

    def unmanaged(self, env: str, keys: Collection[str] = ()) -> list[tuple[str, str]]:
        if not self._fingerprints:
            return []
        db = self._for(env)
        db.connect()
        return self._changed_by_hand(db, db.records())

    def close(self) -> None:
        for db in self._engines.values():
            db.close()


def partial_row(migration: Migration, commit: str, started: float, rule: str, file_path: str):
    """The history row of *migration*, made after it ran so that it says how long that took."""
    def row() -> tuple:
        return (migration.id, migration.sha256, migration.sql, commit,
                int((time.monotonic() - started) * 1000), rule, file_path)

    return row

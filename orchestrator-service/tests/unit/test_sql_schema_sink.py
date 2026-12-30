"""
The SQL sink, against a driver that keeps the history table in memory: what a sync runs, in which order, what it
records, and how a failure is classed. tests/integration/test_sql_schema_sink_databases.py runs the same against Postgres
and MySQL.
"""
from __future__ import annotations

import hashlib
import re
import ssl
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from app.pipeline import datasource_settings, push_attempts, schema_rules, transformer
from app.pipeline.sinks import create_sink, sql_shape, sql_text
from app.pipeline.sinks.base import UNREADABLE, Unreadable
from app.pipeline.sinks.settings import Settings
from app.pipeline.sinks.sql_schema import SchemaFileError, SqlSchemaSink, SqlSyncError, parse, problem_of, Migration
from app.pipeline.stage_sync import place_of

FILE = "db/schema.yaml"
ENGINES = ["postgres", "mysql"]

SCHEMA = """
migrations:
  "0001_init":
    sql: |
      CREATE TABLE users (id int PRIMARY KEY, email varchar(255) NOT NULL);
  "0002_add_phone":
    sql: ALTER TABLE users ADD COLUMN phone varchar(32)
"""


def _data(text: str = SCHEMA):
    return yaml.safe_load(text)


class DriverError(Exception):
    def __init__(self, *args, sqlstate=None):
        super().__init__(*args)
        self.sqlstate = sqlstate


class FakeDatabase:
    """What a server keeps: it outlives the connections to it."""

    def __init__(self):
        self.history: dict | None = None            # {id: row}; None: no table
        self.ran: list[str] = []
        self.said: list[str] = []                   # every statement, and BEGIN / COMMIT / ROLLBACK
        self.fail: dict[str, Exception] = {}        # {part of a statement: what it raises}
        self.shape = sql_shape.empty()              # what the tables are: the shape a sync keeps
        self.views: set[str] = set()
        self.effects: dict[str, Any] = {}           # {part of a statement: what it does to the shape}
        self.defs: dict[tuple[str, str], str] = {}  # {(kind, name): the database's own text of a view or function}
        self.row_counts: dict[str, int] = {}        # {table: the server's estimate of its rows}
        self.seen: dict[str, str] = {}              # {definition id: seen_sha256}
        self.seen_text: dict[str, str] = {}         # {definition id: seen_text}
        self.used: dict[str, str] = {}              # {definition: what depends on it, which a drop refuses}
        self.fail_once: dict[str, Exception] = {}   # as fail, for the first statement only
        self.lock_free = True
        self.connected: list[dict] = []

    def shape_rows(self, kind):
        """The rows of one query of a shape, as the sink reads them from either engine."""
        shape = self.shape
        if kind == "tables":
            return [(name,) for name in shape["tables"]]
        if kind == "columns":
            return [tuple(name.rsplit(".", 1)) + (c["type"], c["null"], c["default"])
                    for name, c in shape["columns"].items()]
        if kind == "indexes":
            return [(i["table"], name, i["def"], i["valid"]) for name, i in shape["indexes"].items()]
        if kind == "constraints":
            return [(c["table"], name.split(".", 1)[1], c["def"]) for name, c in shape["constraints"].items()]
        return []

    def connect(self, **options):
        self.connected.append(options)
        if "connect" in self.fail:
            raise self.fail["connect"]
        return FakeConnection(self)


class Dependents(Exception):
    """Postgres refusing a drop: something depends on it."""

    def __init__(self, what):
        super().__init__(f"cannot drop: {what}")
        self.sqlstate = "2BP01"
        self.diag = SimpleNamespace(message_detail=what)


class ColumnsChanged(Exception):
    sqlstate = "42P16"


class FakeCursor:
    def __init__(self, database):
        self.db, self.found, self.description = database, [], None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchall(self):
        return self.found

    def _answer(self, rows):
        self.found, self.description = rows, ["column"]

    def execute(self, query, args=None):
        db = self.db
        db.said.append(query)
        self.description = None
        for part, error in db.fail.items():
            if part in query:
                raise error
        for part in [p for p in db.fail_once if p in query]:
            raise db.fail_once.pop(part)
        if "current_schema" in query:
            self._answer([("public",)])
        elif "set_config" in query or query.startswith("SET SESSION") or "advisory" in query:
            pass
        elif "GET_LOCK" in query:
            self._answer([(1 if db.lock_free else 0,)])
        elif "RELEASE_LOCK" in query:
            self._answer([(1,)])
        elif "vartrack: definition " in query:
            kind = query.split("vartrack: definition ")[1].split(" */")[0]
            text = db.defs.get((kind, args[1]))
            self._answer([] if text is None else [(text,)])
        elif "vartrack: functions" in query:
            self._answer([(f"{name}()",) for kind, name in sorted(db.defs) if kind == "function" and name == args[1]])
        elif "vartrack: rows" in query:
            table = args[1]
            self._answer([(db.row_counts[table],)] if table in db.row_counts else [])
        elif "vartrack: views" in query:
            self._answer([(name,) for name in sorted(db.views)])
        elif "vartrack: " in query:
            self._answer(db.shape_rows(query.split("vartrack: ")[1].split(" */")[0]))
        elif "pg_tables" in query or "information_schema.tables" in query:
            self._answer([(1,)] if db.history is not None else [])
        elif query.startswith("CREATE TABLE IF NOT EXISTS"):
            db.history = {} if db.history is None else db.history
        elif query.startswith("SELECT id, sha256"):
            self._answer([(r[0], r[1], r[2], r[6], r[7] if len(r) > 7 else None) for r in db.history.values()])
        elif query.startswith("SELECT id, seen_sha256"):
            self._answer([(i, db.seen[i]) for i in db.history if i in db.seen and db.history[i][7] == "defined"])
        elif query.startswith("SELECT sql_text, seen_text"):
            row = db.history.get(args[0])
            self._answer([(row[2], db.seen_text.get(args[0]))] if row and row[7] == "defined" else [])
        elif query.startswith("UPDATE") and "seen_sha256" in query:
            db.seen[args[2]], db.seen_text[args[2]] = args[0], args[1]
        elif query.startswith("INSERT INTO"):
            assert args[0] not in db.history, "duplicate key"
            db.history[args[0]] = args
        elif query.startswith("DELETE FROM"):
            db.history.pop(args[0], None)
        else:
            db.ran.append(query.strip())
            for part, effect in db.effects.items():
                if part in query:
                    effect(db)
            self._definitions(query)

    def _definitions(self, query):
        """What a statement that makes or drops a view or function does to what the database holds."""
        db, text = self.db, query.strip()
        view = re.match(r'CREATE OR REPLACE VIEW \S*?[."`]+(\w+)[."`]* AS (.*)$', text, re.S)
        function = re.match(r'CREATE OR REPLACE FUNCTION (\w+)\(', text)
        drop = re.match(r'DROP (VIEW|FUNCTION) (?:IF EXISTS )?(?:\S*[."`])?(\w+)["`]?$', text)
        if view:
            db.defs[("view", view.group(1))] = f"<{view.group(2)}>"
        elif function:
            db.defs[("function", function.group(1))] = text
        elif drop:
            kind, name = drop.group(1).lower(), drop.group(2)
            if name in db.used:
                raise Dependents(db.used[name])
            db.defs.pop((kind, name), None)


class FakeConnection:
    def __init__(self, database):
        self.db, self.broken, self.closed, self._kept, self._defs = database, False, False, None, {}

    def cursor(self):
        return FakeCursor(self.db)

    def select_db(self, name):
        pass

    def thread_id(self):
        return 7

    def close(self):
        pass

    def begin(self):
        self.db.said.append("BEGIN")
        self._kept = dict(self.db.history or {})
        self._defs = dict(self.db.defs)

    def commit(self):
        self.db.said.append("COMMIT")

    def rollback(self):
        self.db.said.append("ROLLBACK")
        self.db.history = self._kept
        self.db.defs = self._defs

    @contextmanager
    def transaction(self):
        """A transaction, or inside one a savepoint: it takes back what it did, and not what an outer one did."""
        before = (self._kept, self._defs)
        self.begin()
        try:
            yield
        except BaseException:
            self.rollback()
            self._kept, self._defs = before
            raise
        self.commit()
        self._kept, self._defs = before


@pytest.fixture
def database(monkeypatch):
    db = FakeDatabase()
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=db.connect))
    monkeypatch.setitem(sys.modules, "pymysql", SimpleNamespace(connect=db.connect))
    return db


def _settings(engine="postgres", **more):
    return Settings.of("sql", engine=engine, host="db", database="shop", username="vt", password="hunter2", **more)


def _sink(engine="postgres", **more):
    return SqlSchemaSink(settings=_settings(engine, **more), rule_config={"platform": "gh", "datasource": "sql"})


def _sync(sink, data=None, file_path=FILE, commit="a" * 40):
    data = _data() if data is None else data
    return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="sql",
                      env="production", repo="acme/shop", branch="main", commit_sha=commit, file_path=file_path)


# ── A sync ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", ENGINES)
def test_the_migrations_run_once_in_the_order_of_their_names(database, engine):
    data = {"migrations": {"0002_b": {"sql": "SELECT 2"}, "0001_a": {"sql": "SELECT 1"}}}
    first = _sync(_sink(engine), data)
    assert database.ran == ["SELECT 1", "SELECT 2"]
    assert (first["written"], first["note"]) == (2, "applied migration 0001_a; applied migration 0002_b")
    again = _sync(_sink(engine), data)
    assert database.ran == ["SELECT 1", "SELECT 2"]
    assert (again["written"], again["unchanged"], again["note"]) == (0, 2, "")
    row = database.history["0001_a"]
    assert (row[0], row[2], row[3], row[5], row[6]) == ("0001_a", "SELECT 1", "a" * 40, "gh/sql", FILE)


@pytest.mark.parametrize("engine", ENGINES)
def test_a_migration_commits_together_with_its_row(database, engine):
    _sync(_sink(engine), {"migrations": {"0001_a": {"sql": "UPDATE t SET n = n + 1"}}})
    said = database.said
    start = said.index("BEGIN")
    run = said.index("UPDATE t SET n = n + 1")
    insert = next(i for i, q in enumerate(said) if q.startswith("INSERT INTO") and i > start)
    assert start < run < insert < said.index("COMMIT")


def test_a_migration_outside_a_transaction_runs_alone_and_is_recorded_after(database):
    _sync(_sink(), {"migrations": {"0001_a": {"sql": "CREATE INDEX CONCURRENTLY i ON t (c)", "transaction": False}}})
    said = database.said
    assert "BEGIN" not in said
    assert said.index("CREATE INDEX CONCURRENTLY i ON t (c)") < next(
        i for i, q in enumerate(said) if q.startswith("INSERT INTO"))


@pytest.mark.parametrize("engine, settings", [
    ("postgres", ("statement_timeout", "lock_timeout")),
    ("mysql", ("lock_wait_timeout", "innodb_lock_wait_timeout")),
])
def test_the_sessions_time_limits_are_set_and_the_lock_is_taken_and_freed(database, engine, settings):
    _sync(_sink(engine))
    said = " ".join(database.said) if engine == "mysql" else ""
    if engine == "mysql":
        assert all(name in said for name in settings)
        assert said.index("GET_LOCK") < said.index("CREATE TABLE") < said.index("RELEASE_LOCK")
        assert database.connected[0]["read_timeout"] == 240
    else:
        said = " ".join(database.said)
        assert said.index("set_config") < said.index("pg_advisory_lock") < said.index("CREATE TABLE IF NOT EXISTS")
        assert said.index("CREATE TABLE IF NOT EXISTS") < said.index("pg_advisory_unlock")


def test_an_edited_migration_fails_the_file_before_anything_runs(database):
    _sync(_sink())
    database.ran.clear()
    data = _data()
    data["migrations"]["0001_init"]["sql"] = "CREATE TABLE users (id bigint)"
    data["migrations"]["0003_new"] = {"sql": "SELECT 3"}
    with pytest.raises(SqlSyncError, match="applied migration 0001_init was edited") as failure:
        _sync(_sink(), data)
    assert database.ran == []
    assert push_attempts.is_passing(failure.value) is False


def test_another_files_migration_of_the_same_name_says_whose_it_is(database):
    _sync(_sink())
    with pytest.raises(SqlSyncError, match=r"0001_init was edited \(by db/schema.yaml\)"):
        _sync(_sink(), {"migrations": {"0001_init": {"sql": "SELECT 1"}}}, file_path="other.yaml")


def test_a_migration_removed_from_git_is_reported_and_stays(database):
    _sync(_sink())
    data = _data()
    del data["migrations"]["0002_add_phone"]
    result = _sync(_sink(), data)
    assert result["note"] == "migration 0002_add_phone was removed from Git, and stays applied"
    assert "0002_add_phone" in database.history


@pytest.mark.parametrize("engine", ENGINES)
def test_a_failed_migration_stops_the_file_and_the_earlier_ones_stay(database, engine):
    # What each driver raises when the database refuses the statement: the answer is about the user's own file.
    database.fail["ADD COLUMN"] = {
        "postgres": type("DuplicateColumn", (Exception,), {"__module__": "psycopg.errors", "sqlstate": "42701"})(
            "column already exists\nDETAIL: Key (email)=(alice@example.com) is there"),
        "mysql": type("OperationalError", (Exception,), {"__module__": "pymysql.err"})(1060, "column already exists"),
    }[engine]
    with pytest.raises(SqlSyncError) as failure:
        _sync(_sink(engine))
    want = "column already exists" + (" (42701)" if engine == "postgres" else "")
    assert str(failure.value).startswith(f"applied 1 of 2, failed at 0002_add_phone: {want}")
    assert "alice" not in str(failure.value)
    assert "stay applied" in str(failure.value)
    assert "0001_init" in database.history and "0002_add_phone" not in database.history
    assert push_attempts.is_passing(failure.value) is False
    assert SqlSchemaSink.can_restore is False


@pytest.mark.parametrize("engine, error, passing", [
    ("postgres", DriverError("lock not available", sqlstate="55P03"), True),
    ("postgres", DriverError("deadlock", sqlstate="40P01"), True),
    ("postgres", DriverError("syntax error", sqlstate="42601"), False),
    ("postgres", DriverError("canceling statement due to statement timeout", sqlstate="57014"), False),
    ("mysql", DriverError(1205, "Lock wait timeout exceeded"), True),
    ("mysql", DriverError(2013, "Lost connection to MySQL server"), True),
    ("mysql", DriverError(1064, "You have an error in your SQL syntax"), False),
])
def test_a_failure_is_retried_only_when_trying_again_can_get_past_it(database, engine, error, passing):
    database.fail["ADD COLUMN"] = error
    with pytest.raises(Exception) as failure:
        _sync(_sink(engine))
    assert push_attempts.is_passing(failure.value) is passing


def test_a_statement_mysql_ran_too_long_is_stopped_and_not_tried_again(database, monkeypatch):
    database.fail["ADD COLUMN"] = DriverError(2013, "Lost connection (timed out)")
    clock = iter(range(0, 100_000, 300))
    monkeypatch.setattr("app.pipeline.sinks.sql_schema.time.monotonic", lambda: next(clock))
    with pytest.raises(SqlSyncError, match="ran longer than statement_timeout \\(240s\\)") as failure:
        _sync(_sink("mysql"))
    assert "KILL %s" in database.said
    assert push_attempts.is_passing(failure.value) is False


def test_a_database_that_cannot_be_reached_is_retried_and_the_password_is_not_said(database):
    database.fail["connect"] = DriverError("password hunter2 rejected")
    with pytest.raises(ConnectionError) as failure:
        _sync(_sink())
    assert "hunter2" not in str(failure.value) and "***" in str(failure.value)
    assert failure.value.__context__ is None and failure.value.__cause__ is None
    assert push_attempts.is_passing(failure.value) is True


def test_a_lock_another_sync_holds_is_something_passing(database):
    database.lock_free = False
    with pytest.raises(TimeoutError, match="another sync holds the lock") as failure:
        _sync(_sink("mysql"))
    assert database.ran == [] and push_attempts.is_passing(failure.value)


# ── Changes made by hand ──────────────────────────────────────────────────────

def _column(kind="int", null=True, default=None):
    return {"type": kind, "null": null, "default": default}


def test_a_change_made_by_hand_is_reported_until_the_next_migration(database):
    _sync(_sink())
    database.shape["columns"]["users.nickname"] = _column("text")
    assert _sync(_sink())["note"] == "changed outside varTrack since the last sync: users.nickname"
    assert _sink().unmanaged("production") == [("users.nickname", "column added outside varTrack")]
    data = _data()
    data["migrations"]["0003_new"] = {"sql": "SELECT 3"}
    _sync(_sink(), data)
    assert _sink().unmanaged("production") == []


@pytest.mark.parametrize("engine", ENGINES)
def test_the_drift_names_each_object_and_says_what_happened_to_it(database, engine):
    _sync(_sink(engine))
    shape = database.shape
    shape["columns"]["users.email"] = _column("varchar(255)", null=False)
    shape["indexes"]["orders_created"] = {"table": "users", "def": "CREATE INDEX orders_created ON users (id)",
                                          "valid": True}
    shape["constraints"]["users.users_pkey"] = {"table": "users", "def": "PRIMARY KEY (id)"}
    _sync(_sink(engine), {"migrations": {"0001_a": {"sql": "SELECT 1"}}})        # keeps this shape
    del shape["indexes"]["orders_created"]
    shape["columns"]["users.email"] = _column("text", null=True, default="''")
    del shape["constraints"]["users.users_pkey"]
    shape["indexes"]["users_phone"] = {"table": "users", "def": "CREATE INDEX users_phone ON users (id)",
                                       "valid": False}
    assert _sink(engine).unmanaged("production") == [
        ("users.email", "column changed outside varTrack: varchar(255) → text, now accepts NULL, default none → ''"),
        ("orders_created", "index dropped outside varTrack"),
        ("users_phone", "index is not valid"),
        ("users.users_pkey", "constraint dropped outside varTrack"),
    ]


def test_a_table_added_or_dropped_by_hand_is_one_pair_and_not_one_for_each_column(database):
    database.effects["CREATE TABLE users"] = lambda db: (db.shape["tables"].update(users={}),
                                                         db.shape["columns"].update({"users.id": _column()}))
    _sync(_sink(), {"migrations": {"0001_a": {"sql": "CREATE TABLE users (id int)"}}})
    database.shape["tables"]["audit"] = {}
    database.shape["columns"]["audit.id"] = _column()
    database.shape["columns"]["audit.at"] = _column("timestamp")
    assert _sink().unmanaged("production") == [("audit", "table added outside varTrack")]
    database.shape["tables"].pop("audit")
    database.shape["columns"].pop("audit.id")
    database.shape["columns"].pop("audit.at")
    database.shape["tables"].pop("users")
    database.shape["columns"].pop("users.id")
    assert _sink().unmanaged("production") == [("users", "table dropped outside varTrack")]


def test_a_report_holds_fifty_objects_and_says_how_many_more(database):
    _sync(_sink())
    for number in range(53):
        database.shape["columns"][f"users.extra_{number:02d}"] = _column()
    pairs = _sink().unmanaged("production")
    assert len(pairs) == 51 and pairs[0] == ("users.extra_00", "column added outside varTrack")
    assert pairs[-1] == ("…", "and 3 more")
    assert _sync(_sink())["note"].endswith("users.extra_00, users.extra_01, users.extra_02, users.extra_03 and 49 more")


def test_the_shape_is_kept_as_canonical_json_and_its_hash_is_the_rows_sha256(database):
    _sync(_sink())
    row = database.history["_fingerprint"]
    assert row[2] == sql_shape.canonical(database.shape) and row[1] == sql_shape.digest(database.shape)
    assert " " not in row[2].replace("CREATE INDEX", "")
    reordered = sql_shape.empty()
    for kind in reversed(sql_shape.KINDS):
        reordered[kind] = dict(reversed(list(database.shape[kind].items())))
    assert sql_shape.canonical(reordered) == row[2]


@pytest.mark.parametrize("engine", ENGINES)
def test_a_fingerprint_an_older_release_kept_is_replaced_without_a_report(database, engine):
    _sync(_sink(engine))
    database.history["_fingerprint"] = ("_fingerprint", "f" * 64, "", "a" * 40, 0, "gh/sql", "")
    database.shape["columns"]["users.by_hand"] = _column()
    assert _sync(_sink(engine))["note"] == ""
    assert _sink(engine).unmanaged("production") == []
    assert database.history["_fingerprint"][2] == sql_shape.canonical(database.shape)


def test_a_dropped_view_or_an_extensions_table_is_not_in_the_shape(database):
    # Both engines leave views and extension tables out in the query itself; the shape holds what the query returns.
    _sync(_sink())
    queries = " ".join(database.said)
    assert "relkind IN ('r', 'p')" in queries and "deptype = 'e'" in queries
    _sync(_sink("mysql"))
    assert "table_type = 'BASE TABLE'" in " ".join(database.said)


def test_the_fingerprint_can_be_turned_off(database):
    _sync(_sink(schema_fingerprint=False))
    database.shape["columns"]["users.by_hand"] = _column()
    assert _sync(_sink(schema_fingerprint=False))["note"] == ""
    assert "_fingerprint" not in database.history


# ── Drift and the dry run ─────────────────────────────────────────────────────

def test_the_history_reads_back_as_the_files_sql(database):
    sink = _sink()
    flat = transformer._flatten({"migrations": {
        "0001_init": {"sql": _data()["migrations"]["0001_init"]["sql"], "transaction": True},
        "0002_add_phone": _data()["migrations"]["0002_add_phone"]}})
    assert sink.read_values(flat, "sql", "production") == {}            # nothing ran: every key is missing
    _sync(sink)
    live = sink.read_values(flat, "sql", "production")
    assert {k: v for k, v in live.items() if k.endswith(".sql")} == {k: v for k, v in flat.items() if k.endswith(".sql")}
    assert isinstance(live["migrations.0001_init.transaction"], Unreadable)


def test_the_plan_says_what_a_sync_would_run_and_runs_nothing(database):
    planned = _sink().plan(_data(), "production", FILE)
    assert planned["plan"] == ["apply migration 0001_init", "apply migration 0002_add_phone"]
    assert database.history is None and database.ran == []


# ── The file ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("data, says", [
    ({"migration": {}}, "unknown key migration"),
    ({"migrations": {"1_a": {"sql": "x"}}}, "named like 0001_add_users"),
    ({"migrations": {"0001_a": "SELECT 1"}}, "must be a section"),
    ({"migrations": {"0001_a": {"sql": "x", "transacton": False}}}, "unknown key transacton"),
    ({"migrations": {"0001_a": {"sql": "  "}}}, "sql is required"),
    ({"migrations": {"0001_a": {"sql": "x", "transaction": "no"}}}, "must be true or false"),
])
def test_a_file_the_sink_would_have_to_guess_about_is_refused(data, says):
    with pytest.raises(SchemaFileError, match=says):
        parse(data)


def test_a_secret_field_is_refused(database):
    with pytest.raises(SchemaFileError, match="holds no @secret value"):
        _sink().write(flat_data=transformer._flatten(_data()), data=_data(), sync_mode=None, datasource="sql",
                      env="p", repo="r", branch="main", commit_sha="a" * 40, file_path=FILE,
                      secret_fields=["migrations.0001_init.sql"])


@pytest.mark.parametrize("engine, sql, count", [
    ("mysql", "SELECT 1; SELECT 2", 2),
    ("mysql", "SELECT 1;", 1),
    ("mysql", "SELECT 1; -- the end; really\n", 1),
    ("mysql", "SELECT 1; # a comment; with one", 1),
    ("mysql", "SELECT 1--1", 1),
    ("mysql", "INSERT INTO t VALUES ('a;b', \"c;d\", `e;f`)", 1),
    ("mysql", r"INSERT INTO t VALUES ('it\'s; here')", 1),
    ("mysql", "INSERT INTO t VALUES ('it''s; here')", 1),
    ("mysql", "SELECT /* ; */ 1", 1),
    ("mysql", "/*!40101 SET NAMES utf8 */", 1),
    ("mysql", "CREATE TRIGGER t BEFORE INSERT ON u FOR EACH ROW BEGIN SET @a = 1; END", 2),
    ("postgres", "SELECT ';' ; SELECT 2", 2),
    ("postgres", r"SELECT 'a\'; SELECT 2", 2),           # a backslash is itself in a plain string
    ("postgres", r"SELECT E'a\'; still'", 1),
    ("postgres", 'SELECT 1 AS "a;b"', 1),
    ("postgres", "SELECT 1 /* outer /* inner; */ still; */", 1),
    ("postgres", "DO $$ BEGIN PERFORM 1; END $$", 1),
    ("postgres", "CREATE FUNCTION f() RETURNS int AS $body$ SELECT 1; SELECT ';$$'; $body$ LANGUAGE sql", 1),
    ("postgres", "SELECT a$1; SELECT 2", 2),
    ("postgres", "  -- only a comment\n", 0),
])
def test_statements_are_counted_past_strings_names_comments_and_bodies(engine, sql, count):
    assert len(sql_text.statements(sql, engine)) == count


@pytest.mark.parametrize("engine, sql, transaction, says", [
    ("mysql", "CREATE TABLE a (i int); CREATE TABLE b (i int)", True, "holds 2 statements"),
    ("mysql", "-- nothing", True, "holds no statement"),
    ("postgres", "CREATE TABLE a (i int); CREATE TABLE b (i int)", True, None),
    ("postgres", "CREATE TABLE a (i int); COMMIT", True, "take COMMIT out"),
    ("postgres", "  /* go */ begin; SELECT 1", True, "take BEGIN out"),
    ("postgres", "CREATE INDEX CONCURRENTLY i ON t (c); SELECT 1", False, "takes one statement"),
])
def test_what_cannot_run_is_known_before_anything_does(engine, sql, transaction, says):
    found = problem_of(Migration("0001_a", sql, transaction), engine)
    assert found is None if says is None else says in found


def test_one_migration_that_cannot_run_stops_the_ones_before_it(database):
    data = {"migrations": {"0001_a": {"sql": "SELECT 1"}, "0002_b": {"sql": "SELECT 1; SELECT 2"}}}
    with pytest.raises(SqlSyncError, match="0002_b holds 2 statements"):
        _sync(_sink("mysql"), data)
    assert database.ran == []


# ── The datasource ────────────────────────────────────────────────────────────

def test_a_connection_is_plain_unless_the_datasource_asks_for_tls(database):
    _sync(_sink())
    options = database.connected[0]
    assert (options["host"], options["port"], options["dbname"], options["user"]) == ("db", 5432, "shop", "vt")
    assert "sslmode" not in options


@pytest.mark.parametrize("fields, mode, root", [
    ({"ssl": True}, "verify-full", "system"),
    ({"ssl_ca_path": "/ca.pem"}, "verify-full", "/ca.pem"),
    ({"ssl": True, "ssl_allow_invalid_certificates": True}, "require", None),
])
def test_tls_checks_the_servers_certificate_unless_told_not_to(database, fields, mode, root):
    _sync(_sink(**fields))
    assert (database.connected[0]["sslmode"], database.connected[0].get("sslrootcert")) == (mode, root)


def test_mysql_tls_checks_the_name_too(database):
    _sync(_sink("mysql", ssl=True))
    context = database.connected[0]["ssl"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert database.connected[0]["port"] == 3306


def test_a_history_table_that_is_not_a_plain_name_is_refused():
    with pytest.raises(Exception, match="history_table|pattern"):
        SqlSchemaSink(settings=_settings(history_table="x; drop table y"))


BUNDLE = {"datasources": [{"sql": {"tag": "orders", "engine": "postgres", "host": "db", "database": "orders",
                                   "username": "vt"}}]}


@pytest.fixture(autouse=True)
def the_datasource_is_given_a_structure(monkeypatch):
    """config.cue's one sql datasource, sql-orders, keeps a database's structure."""
    monkeypatch.setattr(datasource_settings, "_bundle", lambda: BUNDLE)


def test_a_sql_datasource_gets_the_sql_sink_and_its_database_is_the_target(monkeypatch):
    monkeypatch.setattr(datasource_settings, "_bundle", lambda: BUNDLE)
    rule = {"platform": "gh", "datasource": "sql-orders", "update_strategy": "STRATEGY_SCHEMA"}
    assert type(create_sink(datasource="sql-orders", rule_config=rule, tenant_id="default")) is SqlSchemaSink
    assert place_of("sql-orders", rule, "default", "production") == "db:postgres/orders"
    assert place_of("sql-orders", rule, "default", "staging") == "db:postgres/orders"
    templated = {**rule, "destination_template": "orders_{env}"}
    assert place_of("sql-orders", templated, "default", "production") == "db:postgres/orders_production"
    assert place_of("sql-orders", templated, "default", "staging") == "db:postgres/orders_staging"


@pytest.mark.parametrize("extra, says", [
    ({}, ""),
    ({"prune": True}, ""),
    ({"self_heal": True}, ""),
    ({"destination_template": "orders_{env}"}, ""),
    ({"pr_as_env": True}, "never changes a database"),
])
def test_what_a_sql_rule_may_not_say(extra, says):
    found = schema_rules.problem({"platform": "gh", "datasource": "sql-orders", "update_strategy": "STRATEGY_SCHEMA", **extra})
    assert says in found if says else found == ""


# ── The rule's destination_template names the database ─────────────────────────────────────────────────────────

@pytest.fixture
def server(monkeypatch):
    """A server with several databases, each its own FakeDatabase, made when something connects to it."""
    databases: dict[str, FakeDatabase] = {}

    def connect(**options):
        name = options.get("dbname") or options.get("database")
        return databases.setdefault(name, FakeDatabase()).connect(**options)

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))
    monkeypatch.setitem(sys.modules, "pymysql", SimpleNamespace(connect=connect))
    return databases


def _templated(engine="postgres", template="orders_{env}"):
    rule = {"platform": "gh", "datasource": "sql"}
    if template:
        rule["destination_template"] = template
    return SqlSchemaSink(settings=_settings(engine), rule_config=rule)


def _sync_env(sink, env, data=None, commit="a" * 40):
    data = _data() if data is None else data
    return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="sql", env=env,
                      repo="acme/shop", branch="main", commit_sha=commit, file_path=FILE)


@pytest.mark.parametrize("engine", ENGINES)
def test_each_environment_changes_its_own_database_with_its_own_history(server, engine):
    sink = _templated(engine)
    _sync_env(sink, "staging")
    assert sorted(server) == ["orders_staging"]
    assert list(server["orders_staging"].history) == ["0001_init", "0002_add_phone", "_fingerprint"]
    result = _sync_env(sink, "production", {"migrations": {"0001_init": {"sql": "SELECT 1"}}})
    assert sorted(server) == ["orders_production", "orders_staging"]
    assert result["written"] == 1 and server["orders_production"].ran == ["SELECT 1"]
    assert "0002_add_phone" not in server["orders_production"].history
    sink.close()


def test_no_template_changes_the_datasources_database(server):
    _sync_env(_templated(template=""), "production")
    assert sorted(server) == ["shop"]


def test_an_environment_with_a_slash_or_a_dot_is_made_safe(server):
    _sync_env(_templated(), "release/1.0")
    assert sorted(server) == ["orders_release_1_0"]


@pytest.mark.parametrize("template, says", [
    ("orders; DROP DATABASE x; {env}", "is not a database name"),
    ("orders-{env}", "is not a database name"),
    ("{env}_" + "x" * 70, "is not a database name"),
    ("orders_{team}", "may use {env} and {tenant} only"),
    ("orders_{0}", "may use {env} and {tenant} only"),
])
def test_a_template_that_is_not_a_database_name_is_refused_before_any_connection(server, template, says):
    with pytest.raises(SqlSyncError, match=says.replace("{", r"\{").replace("}", r"\}")):
        _sync_env(_templated(template=template), "production")
    assert server == {}


def test_the_tenant_may_be_in_the_name(server):
    sink = SqlSchemaSink(settings=_settings(), rule_config={"platform": "gh", "datasource": "sql",
                                                      "destination_template": "{tenant}_{env}"}, tenant_id="acme-eu")
    _sync_env(sink, "production")
    assert sorted(server) == ["acme_eu_production"]


def test_drift_and_the_dry_run_ask_the_environments_own_database(server):
    sink = _templated()
    _sync_env(sink, "staging")
    assert sink.plan(_data(), "production", FILE)["plan"] == ["apply migration 0001_init", "apply migration 0002_add_phone"]
    assert sink.plan(_data(), "staging", FILE)["plan"] == []
    assert sorted(server) == ["orders_production", "orders_staging"]
    assert sink.read_values(["migrations.0001_init.sql"], "sql", "production") == {}
    assert "migrations.0001_init.sql" in sink.read_values(["migrations.0001_init.sql"], "sql", "staging")


# ── What a migration leaves, and what it removes ─────────────────────────────

def _index(table="users", valid=True):
    return {"table": table, "def": "CREATE INDEX ...", "valid": valid}


def _makes_the_index(valid=True, name="users_phone"):
    return lambda db: db.shape["indexes"].update({name: _index(valid=valid)})


PHONE_INDEX = {"migrations": {"0001_a": {"sql": "CREATE INDEX users_phone ON users (phone)",
                                         "leaves": {"indexes": ["users_phone"]}}}}


@pytest.mark.parametrize("engine", ENGINES)
def test_a_step_that_leaves_what_it_says_is_recorded_as_run(database, engine):
    database.effects["CREATE INDEX"] = _makes_the_index()
    result = _sync(_sink(engine), PHONE_INDEX)
    assert result["written"] == 1 and result["note"] == "applied migration 0001_a"
    assert database.history["0001_a"][7] == "ran"


@pytest.mark.parametrize("engine", ENGINES)
def test_a_step_already_done_by_hand_is_found_and_not_run(database, engine):
    database.shape["indexes"]["users_phone"] = _index()
    result = _sync(_sink(engine), PHONE_INDEX)
    assert database.ran == [] and result["written"] == 0
    assert result["note"] == "found migration 0001_a: index users_phone is already there"
    row = database.history["0001_a"]
    assert row[7] == "found" and row[4] == 0 and row[2] == PHONE_INDEX["migrations"]["0001_a"]["sql"]
    assert _sync(_sink(engine), PHONE_INDEX)["note"] == ""          # and it stays recorded


def test_what_a_found_step_names_is_the_database_now_and_not_a_change_by_hand(database):
    _sync(_sink(), {"migrations": {"0001_a": {"sql": "SELECT 1"}}})
    database.shape["indexes"]["users_phone"] = _index()                  # made by hand, then written into the file
    result = _sync(_sink(), {"migrations": {"0001_a": {"sql": "SELECT 1"},
                                            "0002_phone_index": PHONE_INDEX["migrations"]["0001_a"]}})
    assert result["note"].startswith("found migration 0002_phone_index")
    assert _sink().unmanaged("production") == []


@pytest.mark.parametrize("engine", ENGINES)
def test_a_step_half_done_fails_the_file_and_records_nothing(database, engine):
    database.shape["columns"]["users.first_name"] = _column("text")
    engine_sink = _ruled(engine, schema_fingerprint=False)
    data = {"migrations": {"0001_a": {"sql": "ALTER TABLE users ADD COLUMN first_name text, ADD COLUMN last_name text",
                                      "leaves": {"columns": ["users.first_name", "users.last_name"]}}}}
    with pytest.raises(SqlSyncError) as failure:
        _sync(engine_sink, data)
    assert str(failure.value) == ("migration 0001_a is half done: column users.first_name is there, "
                                  "column users.last_name is not there: finish it by hand, or split it")
    assert database.ran == [] and "0001_a" not in (database.history or {})


@pytest.mark.parametrize("engine", ENGINES)
def test_a_step_that_leaves_nothing_fails_and_is_not_recorded(database, engine):
    with pytest.raises(SqlSyncError) as failure:
        _sync(_sink(engine), PHONE_INDEX)
    assert str(failure.value).startswith("applied 0 of 1, failed at 0001_a: index users_phone is not there after it ran")
    assert "0001_a" not in database.history
    if engine == "postgres":
        assert "ROLLBACK" in database.said                          # the step is not there at all


@pytest.mark.parametrize("engine", ENGINES)
def test_an_index_that_is_not_valid_is_not_a_step_done(database, engine):
    database.effects["CREATE INDEX"] = _makes_the_index(valid=False)
    with pytest.raises(SqlSyncError, match="index users_phone is not valid after it ran"):
        _sync(_sink(engine), PHONE_INDEX)
    database.shape["indexes"]["users_phone"] = _index(valid=False)
    database.effects.clear()
    with pytest.raises(SqlSyncError, match="half done: index users_phone is there and not valid"):
        _sync(_sink(engine), PHONE_INDEX)


DROP = {"migrations": {"0001_a": {"sql": "DROP TABLE legacy", "destructive": True,
                                  "removes": {"tables": ["legacy"], "columns": ["legacy.id"]}}}}


def _has_legacy(database):
    database.shape["tables"]["legacy"] = {}
    database.shape["columns"]["legacy.id"] = _column()


def _drops_legacy(db):
    db.shape["tables"].pop("legacy")
    db.shape["columns"].pop("legacy.id")


@pytest.mark.parametrize("engine", ENGINES)
def test_a_step_that_removes_what_it_says_is_run_and_one_that_has_nothing_to_remove_is_found(database, engine):
    _has_legacy(database)
    database.effects["DROP TABLE"] = _drops_legacy
    assert _sync(_ruled(engine, schema_fingerprint=False), DROP)["note"] == "applied migration 0001_a"
    database.history.clear()
    result = _sync(_ruled(engine, schema_fingerprint=False), DROP)
    assert result["written"] == 0
    assert result["note"] == "found migration 0001_a: table legacy is already gone, column legacy.id is already gone"


@pytest.mark.parametrize("engine", ENGINES)
def test_a_step_that_leaves_what_it_removes_fails(database, engine):
    _has_legacy(database)
    with pytest.raises(SqlSyncError, match="table legacy is still there after it ran"):
        _sync(_ruled(engine, schema_fingerprint=False), DROP)
    assert "0001_a" not in database.history


@pytest.mark.parametrize("data, why", [
    ({"migrations": {"0001_a": {"sql": "x", "leaves": {"functions": ["f"]}}}}, "unknown key functions"),
    ({"migrations": {"0001_a": {"sql": "x", "leaves": {"columns": ["phone"]}}}}, "columns: phone is written table.column"),
    ({"migrations": {"0001_a": {"sql": "x", "removes": {"tables": ["Users;"]}}}}, "is not a name"),
    ({"migrations": {"0001_a": {"sql": "x", "leaves": ["users_phone"]}}}, "must be a section"),
    ({"migrations": {"0001_a": {"sql": "x", "leaves": {"indexes": "users_phone"}}}}, "must be a list of names"),
])
def test_a_leaves_or_removes_block_that_is_not_a_list_of_names_is_refused(data, why):
    with pytest.raises(SchemaFileError, match=why):
        parse(data)


def test_the_dry_run_says_which_steps_are_found_and_which_run(database):
    database.shape["indexes"]["users_phone"] = _index()
    data = {"migrations": {**PHONE_INDEX["migrations"], "0002_b": {"sql": "SELECT 2"}}}
    plan = _sink().plan(data, "production", FILE)
    assert plan["plan"] == ["record migration 0001_a as found", "apply migration 0002_b"] and plan["problems"] == []
    database.shape["columns"]["users.first_name"] = _column()
    half = {"migrations": {"0001_a": {"sql": "x", "leaves": {"columns": ["users.first_name", "users.last_name"]}}}}
    assert "migration 0001_a is half done" in _sink().plan(half, "production", FILE)["problems"][0]
    assert database.ran == [] and database.history is None


# ── Taking over a live database ──────────────────────────────────────────────

LIVE = {"migrations": {
    "0001_init": {"sql": "CREATE TABLE users (id int)", "leaves": {"tables": ["users"], "columns": ["users.id"]}},
    "0002_orders": {"sql": "CREATE TABLE orders (id int)", "leaves": {"tables": ["orders"]}},
    "0003_phone": {"sql": "ALTER TABLE users ADD COLUMN phone int", "leaves": {"columns": ["users.phone"]}},
}}


def _live(database):
    database.shape["tables"].update(users={}, orders={})
    database.shape["columns"].update({"users.id": _column(), "orders.id": _column()})


def _ruled(engine="postgres", adopt=None, **settings):
    rule = {"platform": "gh", "datasource": "sql"}
    if adopt is not None:
        rule["adopt"] = adopt
    return SqlSchemaSink(settings=_settings(engine, **settings), rule_config=rule)


def _adopt(database, through="0002_orders"):
    return {"production": {"through": through, "shape": sql_shape.digest(database.shape)}}


@pytest.mark.parametrize("engine", ENGINES)
def test_a_database_with_tables_and_no_history_is_refused_with_the_shape_to_adopt(database, engine):
    _live(database)
    with pytest.raises(SqlSyncError) as failure:
        _sync(_ruled(engine), LIVE)
    shape = sql_shape.digest(database.shape)
    assert str(failure.value) == (
        f"the database shop already holds 2 tables and no varTrack history: to take it over, add to the rule in "
        f'config.cue adopt: {{production: {{through: "<the last migration it already has>", shape: "{shape}"}}}}')
    assert database.history is None and database.ran == []              # nothing was changed, not even a table
    assert _ruled(engine).plan(LIVE, "production", FILE)["problems"] == [str(failure.value)]


def test_an_empty_database_and_a_database_the_fingerprint_does_not_claim_are_not_refused(database):
    _sync(_sink(), {"migrations": {"0001_a": {"sql": "SELECT 1"}}})
    database.history = None
    _live(database)
    assert _sync(_ruled(schema_fingerprint=False), {"migrations": {"0001_a": {"sql": "SELECT 1"}}})["written"] == 1


@pytest.mark.parametrize("engine", ENGINES)
def test_the_migrations_up_to_through_are_recorded_as_adopted_and_the_rest_run(database, engine):
    _live(database)
    database.effects["ADD COLUMN phone"] = lambda db: db.shape["columns"].update({"users.phone": _column()})
    sink = _ruled(engine, _adopt(database))
    assert sink.plan(LIVE, "production", FILE)["plan"] == ["adopt migrations 0001_init to 0002_orders",
                                                           "apply migration 0003_phone"]
    result = _sync(sink, LIVE)
    assert result["written"] == 1 and result["note"] == ("adopted migrations 0001_init to 0002_orders; "
                                                         "applied migration 0003_phone")
    assert [(k, v[7], v[4]) for k, v in database.history.items() if k != "_fingerprint"] == [
        ("0001_init", "adopted", 0), ("0002_orders", "adopted", 0), ("0003_phone", "ran", database.history["0003_phone"][4])]
    assert database.ran == ["ALTER TABLE users ADD COLUMN phone int"]
    assert _sink(engine).unmanaged("production") == []


def test_adopt_does_nothing_once_there_is_history(database):
    _live(database)
    database.effects["ADD COLUMN phone"] = lambda db: db.shape["columns"].update({"users.phone": _column()})
    sink = _ruled(adopt=_adopt(database))
    _sync(sink, LIVE)
    again = _ruled(adopt=_adopt(database))
    assert again.plan(LIVE, "production", FILE)["reports"] == ["adopt is done: it can be removed from the rule"]
    assert _sync(again, LIVE)["note"] == "adopt is done: it can be removed from the rule"


@pytest.mark.parametrize("engine", ENGINES)
def test_a_database_that_changed_since_adopt_was_written_is_refused_with_its_shape_now(database, engine):
    _live(database)
    adopt = _adopt(database)
    database.shape["columns"]["users.by_hand"] = _column()
    with pytest.raises(SqlSyncError, match="the database shop changed since adopt was written: its shape is now "
                                           + sql_shape.digest(database.shape)):
        _sync(_ruled(engine, adopt), LIVE)
    assert database.history is None and database.ran == []


def test_through_must_be_a_migration_of_the_file_and_what_it_leaves_must_be_there(database):
    _live(database)
    with pytest.raises(SqlSyncError, match="adopt names 0009_x for production, which is not a migration of the file"):
        _sync(_ruled(adopt=_adopt(database, "0009_x")), LIVE)
    del database.shape["tables"]["orders"]
    with pytest.raises(SqlSyncError, match="migration 0002_orders is adopted, and table orders is not there"):
        _sync(_ruled(adopt=_adopt(database)), LIVE)


@pytest.mark.parametrize("engine", ENGINES)
def test_a_first_migration_that_finds_its_table_says_the_database_is_live_when_nothing_claims_it(database, engine):
    code = {"sqlstate": "42P07"} if engine == "postgres" else {}
    error = DriverError("relation users already exists", **code) if engine == "postgres" else DriverError(1050, "x")
    database.fail["CREATE TABLE users"] = error
    with pytest.raises(SqlSyncError, match="this database already has it: if it is live, take it over with adopt"):
        _sync(_ruled(engine, schema_fingerprint=False), LIVE)


# ── Definitions: views and functions as state ─────────────────────────────────────────────────────────────

VIEWS = """
definitions:
  active_users:
    view: SELECT id, email FROM users WHERE deleted_at IS NULL
  big_orders:
    view: SELECT id, user_id FROM orders WHERE total > 1000
    uses: [active_users]
"""
FUNCTION = """
definitions:
  order_total:
    function: |
      CREATE OR REPLACE FUNCTION order_total(o bigint) RETURNS numeric
      LANGUAGE sql STABLE AS $$ SELECT sum(price) FROM order_lines WHERE order_id = o; $$
"""


def _defined(engine="postgres", **rule):
    return SqlSchemaSink(settings=_settings(engine), rule_config={"platform": "gh", "datasource": "sql", **rule})


def _view(database, name):
    return database.defs.get(("view", name))


def _drift(sink, data):
    keys = list(transformer._flatten(data))
    return sink.unmanaged("production", keys)


@pytest.mark.parametrize("text, says", [
    ("definitions: [a]", "must be a section"),
    ("definitions: {Active: {view: SELECT 1}}", "is named like active_users"),
    ("definitions: {a: {view: SELECT 1, function: x}}", "exactly one of view or function"),
    ("definitions: {a: {}}", "exactly one of view or function"),
    ("definitions: {a: {view: SELECT 1, plan: x}}", "unknown key plan"),
    ("definitions: {a: {view: CREATE VIEW a AS SELECT 1}}", "is the query itself"),
    ("definitions: {a: {view: 'SELECT 1; SELECT 2'}}", "holds one statement"),
    ("definitions: {a: {function: 'CREATE OR REPLACE FUNCTION b() RETURNS int AS $$ SELECT 1 $$ LANGUAGE sql'}}",
     "must be a statement that begins CREATE OR REPLACE FUNCTION a[(]"),
    ("definitions: {a: {view: SELECT 1, uses: [b]}}", "names b, which is not a definition"),
    ("definitions: {a: {view: SELECT 1, uses: [a]}}", "uses itself"),
    ("definitions: {a: {view: SELECT 1, uses: [b]}, b: {view: SELECT 2, uses: [a]}}", "in a circle: a uses b uses a"),
])
def test_a_definitions_section_that_cannot_be_read_fails_the_file(database, text, says):
    with pytest.raises(SchemaFileError, match=says):
        _sync(_defined(), _data(text))
    assert database.history is None


def test_definitions_are_made_in_the_order_of_uses_and_recorded_with_what_the_database_holds(database):
    data = _data(VIEWS.replace("[active_users]", "[active_users]"))
    result = _sync(_defined(), data)
    assert [q for q in database.ran if q.startswith("CREATE OR REPLACE VIEW")] == [
        'CREATE OR REPLACE VIEW "public"."active_users" AS SELECT id, email FROM users WHERE deleted_at IS NULL',
        'CREATE OR REPLACE VIEW "public"."big_orders" AS SELECT id, user_id FROM orders WHERE total > 1000',
    ]
    assert (result["written"], result["note"]) == (2, "created view active_users; created view big_orders")
    row = database.history["definition:big_orders"]
    assert (row[2], row[6], row[7]) == ("SELECT id, user_id FROM orders WHERE total > 1000", FILE, "defined")
    assert database.seen["definition:big_orders"] == hashlib.sha256(b"<SELECT id, user_id FROM orders WHERE total > 1000>"
                                                                    ).hexdigest()
    assert row[1] == hashlib.sha256(row[2].encode()).hexdigest()


def test_a_definition_is_made_again_only_when_git_changes_it(database):
    _sync(_defined(), _data(VIEWS))
    database.ran.clear()
    again = _sync(_defined(), _data(VIEWS))
    assert (again["written"], again["note"], database.ran) == (0, "", [])
    changed = _data(VIEWS)
    changed["definitions"]["active_users"]["view"] = "SELECT id FROM users"
    result = _sync(_defined(), changed)
    assert result["note"] == "replaced view active_users"
    assert _view(database, "active_users") == "<SELECT id FROM users>"
    assert database.history["definition:active_users"][2] == "SELECT id FROM users"


def test_the_migrations_run_before_the_definitions(database):
    data = _data(SCHEMA)
    data.update(_data(VIEWS))
    _sync(_defined(), data)
    ran = database.ran
    assert ran.index("ALTER TABLE users ADD COLUMN phone varchar(32)") < next(
        i for i, q in enumerate(ran) if q.startswith("CREATE OR REPLACE VIEW"))


def test_definitions_do_not_count_as_migrations_to_a_database_that_holds_tables(database):
    database.shape["tables"]["users"] = {}
    with pytest.raises(SqlSyncError, match="already holds 1 table"):
        _sync(_defined(), _data(VIEWS))
    assert database.defs == {}


def test_a_function_is_made_on_postgres_and_refused_on_mysql_before_anything_runs(database):
    result = _sync(_defined(), _data(FUNCTION))
    assert result["note"] == "created function order_total"
    assert ("function", "order_total") in database.defs
    database.defs.clear()
    ran = list(database.ran)
    with pytest.raises(SqlSyncError, match="a function definition is for Postgres: MySQL has views only"):
        _sync(_defined("mysql"), _data(FUNCTION))
    assert database.ran == ran and database.defs == {}


def test_mysql_makes_views_one_at_a_time(database):
    _sync(_defined("mysql"), _data(VIEWS))
    assert 'CREATE OR REPLACE VIEW `shop`.`active_users` AS SELECT id, email FROM users WHERE deleted_at IS NULL' in database.ran
    assert "BEGIN" not in database.said


def test_a_view_changed_by_hand_is_reported_and_left_alone_without_self_heal(database):
    _sync(_defined(), _data(VIEWS))
    database.defs[("view", "active_users")] = "<SELECT 1>"
    database.ran.clear()
    result = _sync(_defined(), _data(VIEWS))
    assert (result["written"], database.ran) == (0, [])
    assert _drift(_defined(), _data(VIEWS)) == [("active_users", "view changed outside varTrack")]


def test_a_definition_keeps_the_text_the_database_held_right_after_it_was_made(database):
    _sync(_defined(), _data(VIEWS))
    text = "<SELECT id, email FROM users WHERE deleted_at IS NULL>"
    assert database.seen_text["definition:active_users"] == text
    assert database.seen["definition:active_users"] == hashlib.sha256(text.encode()).hexdigest()


def test_what_a_definition_was_when_made_and_is_now_says_whether_it_changed_or_was_dropped(database):
    _sync(_defined(self_heal=False), _data(VIEWS))
    same = _defined().definition_change("production", "active_users")
    assert (same["state"], same["kind"], same["selfHeal"], same["truncated"]) == ("same", "view", False, False)
    assert same["git"] == "SELECT id, email FROM users WHERE deleted_at IS NULL"
    assert same["madeAs"] == same["now"] == "<SELECT id, email FROM users WHERE deleted_at IS NULL>"

    database.defs[("view", "active_users")] = "<SELECT 1>"
    changed = _defined(self_heal=True).definition_change("production", "active_users")
    assert (changed["state"], changed["now"], changed["selfHeal"]) == ("changed", "<SELECT 1>", True)
    assert changed["madeAs"] == "<SELECT id, email FROM users WHERE deleted_at IS NULL>"

    del database.defs[("view", "active_users")]
    dropped = _defined().definition_change("production", "active_users")
    assert (dropped["state"], dropped["now"]) == ("dropped", None)


def test_a_name_varTrack_made_no_definition_of_is_not_answered_and_a_long_text_is_cut(database):
    _sync(_defined(), _data(VIEWS))
    assert _defined().definition_change("production", "users") is None
    database.defs[("view", "active_users")] = "x" * 250_000
    long = _defined().definition_change("production", "active_users")
    assert len(long["now"]) == 200_000 and long["truncated"] is True


def test_the_definitions_found_changed_are_named_with_their_kind_for_the_web_ui(database):
    _sync(_defined(), _data(VIEWS))
    sink = _defined()
    assert _drift(sink, _data(VIEWS)) == [] and sink.changed_definitions == {}
    database.defs[("view", "active_users")] = "<SELECT 1>"
    del database.defs[("view", "big_orders")]
    sink = _defined()
    _drift(sink, _data(VIEWS))
    assert sink.changed_definitions == {"active_users": "view", "big_orders": "view"}


def test_self_heal_makes_a_view_changed_by_hand_again_from_git(database):
    _sync(_defined(self_heal=True), _data(VIEWS))
    database.defs[("view", "active_users")] = "<SELECT 1>"
    result = _sync(_defined(self_heal=True), _data(VIEWS))
    assert result["note"] == "replaced view active_users"
    assert _view(database, "active_users") == "<SELECT id, email FROM users WHERE deleted_at IS NULL>"
    assert _drift(_defined(self_heal=True), _data(VIEWS)) == []


def test_a_view_that_is_gone_is_made_again_and_is_reported_while_it_is_gone(database):
    _sync(_defined(), _data(VIEWS))
    del database.defs[("view", "big_orders")]
    assert _drift(_defined(), _data(VIEWS)) == [("big_orders", "view was dropped outside varTrack")]
    assert _sync(_defined(), _data(VIEWS))["note"] == "created view big_orders"


def test_a_migration_that_moves_a_view_out_of_the_way_is_followed_by_its_definition_in_the_same_sync(database):
    _sync(_defined(), _data(VIEWS))
    data = _data(VIEWS)
    data["migrations"] = {"0001_widen": {
        "sql": "DROP VIEW big_orders", "destructive": True, "removes": {"views": ["big_orders"]}}}
    database.effects["DROP VIEW big_orders"] = lambda db: db.defs.pop(("view", "big_orders"), None) and db.views.discard("big_orders")
    database.views.add("big_orders")
    database.shape["tables"]["users"] = {}              # a database that is not empty: the history says whose it is
    result = _sync(_defined(), data)
    assert result["note"].startswith("applied migration 0001_widen; created view big_orders")
    assert _view(database, "big_orders") is not None


def test_a_definition_gone_from_git_stays_and_is_said_without_prune(database):
    _sync(_defined(), _data(VIEWS))
    data = _data(VIEWS)
    del data["definitions"]["big_orders"]
    result = _sync(_defined(), data)
    assert "definition big_orders was removed from Git, and stays" in result["note"]
    assert _view(database, "big_orders") is not None and "definition:big_orders" in database.history


def test_prune_drops_a_definition_gone_from_git_and_never_with_cascade(database):
    _sync(_defined(prune=True), _data(VIEWS))
    data = _data(VIEWS)
    del data["definitions"]["big_orders"]
    result = _sync(_defined(prune=True), data)
    assert result["note"] == "dropped view big_orders"
    assert _view(database, "big_orders") is None and "definition:big_orders" not in database.history
    assert not any("CASCADE" in q.upper() for q in database.said)


def test_prune_leaves_what_prune_protection_names(database):
    rule = {"prune": {"enabled": True, "protection": ["big_*"]}}
    _sync(_defined(**rule), _data(VIEWS))
    data = _data(VIEWS)
    del data["definitions"]["big_orders"]
    result = _sync(_defined(**rule), data)
    assert "definition big_orders was removed from Git, and stays" in result["note"]
    assert _view(database, "big_orders") is not None


def test_prune_drops_in_the_order_that_what_depends_on_a_view_is_dropped_first(database):
    _sync(_defined(prune=True), _data(VIEWS))
    database.used["active_users"] = "view big_orders depends on view active_users"
    data = {"definitions": {}}
    sink = _defined(prune=True)
    # big_orders is dropped first, then active_users: the dependency is gone when it is tried again
    original = database.used["active_users"]
    database.effects["DROP VIEW IF EXISTS \"public\".\"big_orders\""] = lambda db: db.used.pop("active_users", None)
    result = _sync(sink, data)
    assert original and result["note"] == "dropped view big_orders; dropped view active_users"


def test_prune_fails_naming_what_still_needs_a_view_that_git_no_longer_has(database):
    _sync(_defined(prune=True), _data(VIEWS))
    database.used["active_users"] = "table reports depends on view active_users"
    data = _data(VIEWS)
    del data["definitions"]["active_users"]
    del data["definitions"]["big_orders"]
    with pytest.raises(SqlSyncError, match="view active_users is not in Git, and something still depends on it.*"
                                            "table reports depends on view active_users"):
        _sync(_defined(prune=True), data)
    assert _view(database, "active_users") is not None and "definition:active_users" in database.history


def test_a_view_whose_columns_change_is_dropped_and_made_again_with_what_uses_it(database):
    _sync(_defined(), _data(VIEWS))
    changed = _data(VIEWS)
    changed["definitions"]["active_users"]["view"] = "SELECT id FROM users"
    database.fail_once['CREATE OR REPLACE VIEW "public"."active_users"'] = ColumnsChanged("cannot drop columns")
    database.ran.clear()
    result = _sync(_defined(), changed)
    assert result["note"] == "replaced view active_users (and big_orders, which use it)"
    assert _view(database, "active_users") == "<SELECT id FROM users>"
    assert _view(database, "big_orders") is not None
    drops = [q for q in database.said if q.startswith("DROP VIEW")]
    assert drops == ['DROP VIEW IF EXISTS "public"."big_orders"', 'DROP VIEW IF EXISTS "public"."active_users"']


def test_a_view_that_something_else_depends_on_fails_naming_it_and_changes_nothing(database):
    _sync(_defined(), _data(VIEWS))
    changed = _data(VIEWS)
    changed["definitions"]["active_users"]["view"] = "SELECT id FROM users"
    database.fail_once['CREATE OR REPLACE VIEW "public"."active_users"'] = ColumnsChanged("cannot drop columns")
    database.used["active_users"] = "table reports depends on view active_users"
    with pytest.raises(SqlSyncError, match="active_users changes its columns.*not a definition depends on it: "
                                            "table reports depends on view active_users"):
        _sync(_defined(), changed)
    assert _view(database, "active_users") == "<SELECT id, email FROM users WHERE deleted_at IS NULL>"
    assert _view(database, "big_orders") is not None
    assert database.history["definition:active_users"][2].startswith("SELECT id, email")


def test_on_postgres_one_failing_definition_leaves_none_of_them(database):
    database.fail['CREATE OR REPLACE VIEW "public"."big_orders"'] = DriverError("syntax error", sqlstate="42601")
    with pytest.raises(SqlSyncError, match="syntax error") as failure:
        _sync(_defined(), _data(VIEWS))
    assert "already made" not in str(failure.value)
    assert _view(database, "active_users") is None and "definition:active_users" not in database.history


def test_on_mysql_the_failure_names_the_definitions_made_before_it(database):
    database.fail["`big_orders`"] = DriverError(1064, "syntax error")
    with pytest.raises(SqlSyncError, match="already made: create view active_users"):
        _sync(_defined("mysql"), _data(VIEWS))
    assert _view(database, "active_users") is not None and "definition:active_users" in database.history


def test_the_dry_run_names_each_definition_it_would_make_replace_or_drop(database):
    sink = _defined(prune=True)
    assert sink.plan(_data(VIEWS), "production", FILE)["plan"] == ["create view active_users", "create view big_orders"]
    _sync(sink, _data(VIEWS))
    changed = _data(VIEWS)
    changed["definitions"]["active_users"]["view"] = "SELECT id FROM users"
    del changed["definitions"]["big_orders"]
    assert sink.plan(changed, "production", FILE)["plan"] == ["replace view active_users", "drop view big_orders"]
    assert _view(database, "big_orders") is not None


def test_what_the_history_holds_of_a_definition_is_what_drift_compares(database):
    _sync(_defined(), _data(VIEWS))
    keys = list(transformer._flatten(_data(VIEWS)))
    held = _defined().read_values(keys, "sql", "production")
    assert held["definitions.active_users.view"] == "SELECT id, email FROM users WHERE deleted_at IS NULL"
    assert held["definitions.big_orders.uses.0"] is UNREADABLE or isinstance(held["definitions.big_orders.uses.0"], Unreadable)


# ── Staging first: after ──────────────────────────────────────────────────────────────────────────────────

def _after(engine="postgres", **more):
    rule = {"platform": "gh", "datasource": "sql", "destination_template": "orders_{env}",
            "branch_map": {"develop": "staging", "main": "production"}, "after": {"production": "staging"}, **more}
    return SqlSchemaSink(settings=_settings(engine), rule_config=rule)


@pytest.mark.parametrize("engine", ENGINES)
def test_production_waits_until_staging_has_what_it_would_apply(server, engine):
    sink = _after(engine)
    held = _sync_env(sink, "production")
    assert held["written"] == 0
    assert held["waiting"] == ("waiting for staging: migration 0001_init is not applied there yet; "
                               "migration 0002_add_phone is not applied there yet")
    assert held["note"] == held["waiting"]
    assert server["orders_production"].history is None and server["orders_production"].ran == []   # nothing was made
    _sync_env(sink, "staging")
    done = _sync_env(sink, "production")
    assert "waiting" not in done and done["written"] == 2
    assert list(server["orders_production"].history) == ["0001_init", "0002_add_phone", "_fingerprint"]


def test_only_what_staging_lacks_is_named_and_a_different_text_there_holds_it_back(server):
    sink = _after()
    first = {"migrations": {"0001_init": {"sql": "CREATE TABLE users (id int)"}}}
    _sync_env(sink, "staging", first)
    both = {"migrations": {**first["migrations"], "0002_x": {"sql": "SELECT 2"}}}
    assert _sync_env(sink, "production", both)["waiting"] == "waiting for staging: migration 0002_x is not applied there yet"
    other = {"migrations": {"0001_init": {"sql": "CREATE TABLE users (id bigint)"}}}
    assert _sync_env(sink, "production", other)["waiting"] == (
        "waiting for staging: migration 0001_init is not the same there")


def test_production_waits_for_a_definition_staging_has_not_made_yet(server):
    sink = _after()
    data = _data(VIEWS)
    held = _sync_env(sink, "production", data)
    assert held["waiting"] == ("waiting for staging: view active_users is not made there yet; "
                               "view big_orders is not made there yet")
    _sync_env(sink, "staging", data)
    assert "waiting" not in _sync_env(sink, "production", data)


def test_a_sync_of_an_environment_nothing_waits_for_is_not_held(server):
    assert "waiting" not in _sync_env(_after(), "staging")


def test_more_than_three_lacks_are_counted(server):
    data = {"migrations": {f"000{i}_m": {"sql": f"SELECT {i}"} for i in range(1, 6)}}
    held = _sync_env(_after(), "production", data)
    assert held["waiting"].endswith("and 2 more") and held["waiting"].count("migration") == 3


def test_the_dry_run_says_production_would_wait(server):
    sink = _after()
    report = sink.plan(_data(), "production", FILE)
    assert report["waiting"].startswith("waiting for staging: migration 0001_init is not applied there yet")
    assert report["plan"][-1] == report["waiting"]
    assert "waiting" not in sink.plan(_data(), "staging", FILE)


@pytest.mark.parametrize("after, says", [
    ({"production": "qa"}, ""),                                  # qa is another rule's: known at the sync
    ({"qa": "staging"}, "after names qa, which is not an environment of the rule"),
    ({"production": "production"}, "after: production waits for itself"),
    ({"production": "staging", "staging": "production"}, "they wait for each other"),
])
def test_after_that_cannot_be_right_is_refused_at_load(after, says):
    rule = {"platform": "gh", "datasource": "sql-orders", "update_strategy": "STRATEGY_SCHEMA", "branch_map": {"develop": "staging", "main": "production"},
            "after": after}
    found = schema_rules.problem(rule)
    assert says in found if says else found == ""


def test_after_is_for_a_database_rule_only():
    assert "after applies to a database rule only" in schema_rules.problem(
        {"platform": "gh", "datasource": "redis", "after": {"production": "staging"}})


def test_what_a_sync_did_is_told_to_the_event_list(database):
    first = _sync(_defined(prune=True), _data(VIEWS))
    assert first["events"] == [
        {"reason": "DefinitionChanged", "message": "created view active_users in shop"},
        {"reason": "DefinitionChanged", "message": "created view big_orders in shop"}]
    smaller = _data(VIEWS)
    del smaller["definitions"]["big_orders"]
    assert _sync(_defined(prune=True), smaller)["events"] == [
        {"reason": "DefinitionDropped", "message": "dropped view big_orders in shop"}]
    assert "events" not in _sync(_defined(prune=True), smaller)


def test_what_a_migration_leaves_and_removes_is_not_drift(database):
    data = {"migrations": {
        "0001_init": {"sql": "CREATE TABLE users (id int)", "leaves": {"tables": ["users"], "columns": ["users.id"]}},
        "0002_drop": {"sql": "DROP TABLE legacy", "destructive": True, "removes": {"tables": ["legacy"]}}}}
    database.shape["tables"]["legacy"] = {}
    database.effects["CREATE TABLE users"] = lambda db: db.shape["tables"].update(users={})
    database.effects["DROP TABLE legacy"] = lambda db: db.shape["tables"].pop("legacy")
    data["migrations"]["0001_init"]["leaves"]["columns"] = []
    _sync(_sink(schema_fingerprint=False), data)
    keys = list(transformer._flatten(data))
    held = _sink().read_values(keys, "sql", "production")
    assert set(held) == set(keys)                                          # every key is answered
    assert held["migrations.0001_init.sql"] == "CREATE TABLE users (id int)"
    assert all(isinstance(v, Unreadable) for k, v in held.items() if not k.endswith(".sql"))


# ── Lock and size warnings ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine, sql, table, what", [
    ("postgres", "CREATE INDEX users_email ON users (email)", "users", "blocks writes to users while it builds"),
    ("postgres", "CREATE UNIQUE INDEX IF NOT EXISTS i ON ONLY billing.invoices (n)", "billing.invoices",
     "blocks writes to billing.invoices while it builds"),
    ("postgres", "ALTER TABLE users ALTER COLUMN age TYPE bigint", "users", "rewrites users, blocking reads and writes"),
    ("postgres", "ALTER TABLE users ALTER age SET DATA TYPE bigint", "users", "rewrites users, blocking reads and writes"),
    ("postgres", "ALTER TABLE users ALTER COLUMN age SET NOT NULL", "users", "reads the whole of users under a lock"),
    ("postgres", "ALTER TABLE orders ADD CONSTRAINT o_u FOREIGN KEY (u) REFERENCES users (id)", "orders",
     "reads the whole of orders under a lock"),
    ("postgres", "ALTER TABLE orders ADD CONSTRAINT c CHECK (n > 0)", "orders", "reads the whole of orders under a lock"),
    ("mysql", "ALTER TABLE users MODIFY COLUMN age bigint", "users",
     "copies users: add ALGORITHM=INSTANT or INPLACE to make it fail instead"),
    ("mysql", "ALTER TABLE users CHANGE age years bigint", "users",
     "copies users: add ALGORITHM=INSTANT or INPLACE to make it fail instead"),
    ("postgres", "UPDATE users SET a = 1", "users",
     "locks every row of users it changes until it ends: split it over several migrations"),
    ("mysql", "DELETE FROM `users` WHERE a = 1", "users",
     "locks every row of users it changes until it ends: split it over several migrations"),
])
def test_a_statement_that_locks_or_rewrites_a_table_is_recognised(engine, sql, table, what):
    from app.pipeline.sinks import sql_warnings
    assert sql_warnings.findings(sql, engine) == [(table, what)]


@pytest.mark.parametrize("engine, sql", [
    ("postgres", "CREATE INDEX CONCURRENTLY i ON users (email)"),
    ("postgres", "ALTER TABLE orders ADD CONSTRAINT c CHECK (n > 0) NOT VALID"),
    ("postgres", "ALTER TABLE users ADD COLUMN age int"),
    ("postgres", "SELECT 'UPDATE users SET a = 1'"),
    ("postgres", "INSERT INTO log (m) VALUES ('ALTER TABLE users ALTER COLUMN a TYPE int')"),
    ("mysql", "ALTER TABLE users MODIFY age bigint, ALGORITHM=INPLACE"),
    ("mysql", "ALTER TABLE users ADD COLUMN age int"),
    ("mysql", "CREATE INDEX i ON users (email)"),               # an online change in MySQL
])
def test_what_does_not_lock_or_rewrite_a_table_is_not_recognised(engine, sql):
    from app.pipeline.sinks import sql_warnings
    assert sql_warnings.findings(sql, engine) == []


@pytest.mark.parametrize("rows, said", [(999, "999"), (120_000, "120K"), (2_100_000, "2.1M"), (3_000_000, "3M")])
def test_a_row_count_is_said_short(rows, said):
    from app.pipeline.sinks import sql_warnings
    assert sql_warnings.about(rows) == said


def test_a_large_table_is_warned_about_in_the_dry_run_and_the_note_and_a_small_one_is_not(database):
    data = {"migrations": {"0001_init": {"sql": "CREATE TABLE users (id int)"},
                           "0002_age": {"sql": "ALTER TABLE users ALTER COLUMN age SET NOT NULL"}}}
    database.shape["tables"]["users"] = {}
    database.history = {}
    database.row_counts["users"] = 2_100_000
    sink = _sink()
    said = "migration 0002_age reads the whole of users under a lock: users has about 2.1M rows here"
    assert said in sink.plan(data, "production", FILE)["reports"]
    database.row_counts["users"] = 99_999
    assert not any("under a lock" in r for r in sink.plan(data, "production", FILE)["reports"])
    database.row_counts["users"] = 2_100_000
    assert said in _sync(sink, data)["note"]                                  # said, and the sync still ran
    assert "ALTER TABLE users ALTER COLUMN age SET NOT NULL" in database.ran


def test_the_threshold_is_the_datasources_and_an_estimate_the_server_has_not_made_is_no_warning(database):
    data = {"migrations": {"0001_a": {"sql": "UPDATE users SET a = 1"}}}
    database.history = {}
    database.row_counts["users"] = 5_000
    assert _sink(large_table_rows=1000).plan(data, "production", FILE)["reports"] == [
        "migration 0001_a locks every row of users it changes until it ends: split it over several migrations: "
        "users has about 5K rows here"]
    assert _sink().plan(data, "production", FILE)["reports"] == []
    database.row_counts.clear()                                                # never analysed: no number
    assert _sink(large_table_rows=1).plan(data, "production", FILE)["reports"] == []


def test_a_database_says_what_it_holds_one_entry_for_each_object(database):
    _sync(_sink())
    database.shape["tables"]["users"] = {}
    database.shape["columns"]["users.email"] = {"type": "text", "null": False, "default": None}
    held = _sink().contents("production")
    assert held["migration 0001_init"].startswith("sha256 ") and len(held["migration 0001_init"]) == len("sha256 ") + 12
    assert held["table users"] == "" and held["column users.email"] == "text not null"
    assert not any(name.startswith("migration _") or "fingerprint" in name for name in held)


def test_a_view_a_found_migration_and_an_adopted_one_say_how_they_came_to_be(database):
    _sync(_sink())
    database.history["0001_init"] = (*database.history["0001_init"][:7], "found")
    held = _sink().contents("production")
    assert held["migration 0001_init"].endswith(", found")

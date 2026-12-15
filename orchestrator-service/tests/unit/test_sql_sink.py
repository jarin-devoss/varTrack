"""
The SQL sink, against a driver that keeps the history table in memory: what a sync runs, in which order, what it
records, and how a failure is classed. tests/integration/test_sql_sink_databases.py runs the same against Postgres
and MySQL.
"""
from __future__ import annotations

import ssl
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import yaml

from app.pipeline import datasource_settings, push_attempts, schema_rules, transformer
from app.pipeline.sinks import create_sink, sql_text
from app.pipeline.sinks.base import Unreadable
from app.pipeline.sinks.settings import Settings
from app.pipeline.sinks.sql import SchemaFileError, SqlSink, SqlSyncError, parse, problem_of, Migration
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
        self.shape = [("users", "id", "int")]
        self.lock_free = True
        self.connected: list[dict] = []

    def connect(self, **options):
        self.connected.append(options)
        if "connect" in self.fail:
            raise self.fail["connect"]
        return FakeConnection(self)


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
        if "current_schema" in query:
            self._answer([("public",)])
        elif "set_config" in query or query.startswith("SET SESSION") or "advisory" in query:
            pass
        elif "GET_LOCK" in query:
            self._answer([(1 if db.lock_free else 0,)])
        elif "RELEASE_LOCK" in query:
            self._answer([(1,)])
        elif "pg_tables" in query or "information_schema.tables" in query:
            self._answer([(1,)] if db.history is not None else [])
        elif query.startswith("CREATE TABLE IF NOT EXISTS"):
            db.history = {} if db.history is None else db.history
        elif query.startswith("SELECT id, sha256"):
            self._answer([(r[0], r[1], r[2], r[6]) for r in db.history.values()])
        elif query.startswith("INSERT INTO"):
            assert args[0] not in db.history, "duplicate key"
            db.history[args[0]] = args
        elif query.startswith("DELETE FROM"):
            db.history.pop(args[0], None)
        elif "information_schema.columns" in query:
            self._answer(list(db.shape))
        elif "pg_indexes" in query or "information_schema.statistics" in query:
            self._answer([])
        else:
            db.ran.append(query.strip())


class FakeConnection:
    def __init__(self, database):
        self.db, self.broken, self.closed, self._kept = database, False, False, None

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

    def commit(self):
        self.db.said.append("COMMIT")

    def rollback(self):
        self.db.said.append("ROLLBACK")
        self.db.history = self._kept

    @contextmanager
    def transaction(self):
        self.begin()
        try:
            yield
        except BaseException:
            self.rollback()
            raise
        self.commit()


@pytest.fixture
def database(monkeypatch):
    db = FakeDatabase()
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=db.connect))
    monkeypatch.setitem(sys.modules, "pymysql", SimpleNamespace(connect=db.connect))
    return db


def _settings(engine="postgres", **more):
    return Settings.of("sql", engine=engine, host="db", database="shop", username="vt", password="hunter2", **more)


def _sink(engine="postgres", **more):
    return SqlSink(settings=_settings(engine, **more), rule_config={"platform": "gh", "datasource": "sql"})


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
    database.fail["ADD COLUMN"] = DriverError("column already exists")
    with pytest.raises(SqlSyncError) as failure:
        _sync(_sink(engine))
    assert str(failure.value).startswith("applied 1 of 2, failed at 0002_add_phone: DriverError: column already exists")
    assert "stay applied" in str(failure.value)
    assert "0001_init" in database.history and "0002_add_phone" not in database.history
    assert push_attempts.is_passing(failure.value) is False
    assert SqlSink.can_restore is False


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
    monkeypatch.setattr("app.pipeline.sinks.sql.time.monotonic", lambda: next(clock))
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

def test_a_change_made_by_hand_is_reported_until_the_next_migration(database):
    _sync(_sink())
    database.shape.append(("users", "by_hand", "int"))
    assert _sync(_sink())["note"] == "the tables were changed outside varTrack since the last sync"
    assert _sink().unmanaged("production") == [("schema", "the tables were changed outside varTrack since the last sync")]
    data = _data()
    data["migrations"]["0003_new"] = {"sql": "SELECT 3"}
    _sync(_sink(), data)
    assert _sink().unmanaged("production") == []


def test_the_fingerprint_can_be_turned_off(database):
    _sync(_sink(schema_fingerprint=False))
    database.shape.append(("users", "by_hand", "int"))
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
        SqlSink(settings=_settings(history_table="x; drop table y"))


BUNDLE = {"datasources": [{"sql": {"tag": "orders", "engine": "postgres", "host": "db", "database": "orders",
                                   "username": "vt"}}]}


def test_a_sql_datasource_gets_the_sql_sink_and_its_database_is_the_target(monkeypatch):
    monkeypatch.setattr(datasource_settings, "_bundle", lambda: BUNDLE)
    rule = {"platform": "gh", "datasource": "sql-orders"}
    assert type(create_sink(datasource="sql-orders", rule_config=rule, tenant_id="default")) is SqlSink
    assert place_of("sql-orders", rule, "default", "production") == "db:postgres/orders"
    assert place_of("sql-orders", rule, "default", "staging") == "db:postgres/orders"
    templated = {**rule, "destination_template": "orders_{env}"}
    assert place_of("sql-orders", templated, "default", "production") == "db:postgres/orders_production"
    assert place_of("sql-orders", templated, "default", "staging") == "db:postgres/orders_staging"


@pytest.mark.parametrize("extra, says", [
    ({}, ""),
    ({"prune": True}, "prune does not apply"),
    ({"self_heal": True}, "self_heal does not apply"),
    ({"destination_template": "orders_{env}"}, ""),
    ({"pr_as_env": True}, "never changes a database"),
])
def test_what_a_sql_rule_may_not_say(extra, says):
    found = schema_rules.problem({"platform": "gh", "datasource": "sql-orders", **extra})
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
    return SqlSink(settings=_settings(engine), rule_config=rule)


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
    sink = SqlSink(settings=_settings(), rule_config={"platform": "gh", "datasource": "sql",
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

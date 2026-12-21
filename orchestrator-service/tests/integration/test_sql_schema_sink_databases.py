"""
tests/integration/test_sql_schema_sink_databases.py

The SQL sink against real Postgres and MySQL: their locks, time limits, transactions and schema statements, which
the unit tests (tests/unit/test_sql_schema_sink.py) only model, and a worker killed in the middle of a migration.

Skipped unless VARTRACK_TEST_POSTGRES or VARTRACK_TEST_MYSQL names a server to use, as a user who may create
databases (a throwaway server: databases named vt_test_* are created and dropped):

    docker run --rm -d -p 25432:5432 -e POSTGRES_USER=vt -e POSTGRES_PASSWORD=vt-pass postgres:17
    docker run --rm -d -p 23306:3306 -e MYSQL_ROOT_PASSWORD=vt-pass mysql:8
    VARTRACK_TEST_POSTGRES=postgres://vt:vt-pass@127.0.0.1:25432/vt \
    VARTRACK_TEST_MYSQL=mysql://root:vt-pass@127.0.0.1:23306/mysql \
        python -m pytest tests/integration/test_sql_schema_sink_databases.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from urllib.parse import urlsplit

import pytest

from app.pipeline import push_attempts, transformer
from app.pipeline.sinks.settings import Settings
from app.pipeline.sinks.sql_schema import SqlBusy, SqlSchemaSink, SqlSyncError

SERVERS = {"postgres": os.environ.get("VARTRACK_TEST_POSTGRES", ""),
           "mysql": os.environ.get("VARTRACK_TEST_MYSQL", "")}
FILE = "db/schema.yaml"


class Server:
    """A database made for one test, and a connection of the test's own to it."""

    def __init__(self, engine: str, url: str):
        self.engine = engine
        parts = urlsplit(url)
        self.login = {"host": parts.hostname, "port": parts.port, "user": parts.username, "password": parts.password}
        self.admin_database = parts.path.lstrip("/")
        self.name = f"vt_test_{uuid.uuid4().hex[:8]}"
        self.admin = self.connect(self.admin_database)
        self.query(f"CREATE DATABASE {self.name}", on=self.admin)
        self.conn = self.connect(self.name)

    def connect(self, database: str):
        if self.engine == "postgres":
            import psycopg
            return psycopg.connect(dbname=database, autocommit=True, **self.login)
        import pymysql
        return pymysql.connect(database=database, autocommit=True, **self.login)

    def query(self, sql: str, args=None, on=None) -> list:
        with (on or self.conn).cursor() as cursor:
            cursor.execute(sql, args)
            return list(cursor.fetchall()) if cursor.description else []

    def tables(self) -> set[str]:
        schema = "'public'" if self.engine == "postgres" else f"'{self.name}'"
        return {r[0] for r in self.query(
            f"SELECT table_name FROM information_schema.tables WHERE table_schema = {schema}")}

    def settings(self, **more) -> dict:
        return {"engine": self.engine, "host": self.login["host"], "port": self.login["port"],
                "database": self.name, "username": self.login["user"], "password": self.login["password"], **more}

    def sink(self, rule: dict | None = None, **more) -> SqlSchemaSink:
        return SqlSchemaSink(settings=Settings.of("sql", **self.settings(**more)),
                       rule_config={"platform": "gh", "datasource": "sql", **(rule or {})})

    def running(self, part: str) -> int:
        """How many sessions of the test's database are running a statement holding *part*."""
        if self.engine == "postgres":
            sql = ("SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND state = 'active' "
                   "AND query LIKE %s AND pid <> pg_backend_pid()")
        else:
            sql = ("SELECT count(*) FROM information_schema.processlist WHERE db = %s AND command = 'Query' "
                   "AND info LIKE %s AND id <> connection_id()")
        return self.query(sql, (self.name, f"%{part}%"))[0][0]

    def close(self) -> None:
        self.conn.close()
        force = " WITH (FORCE)" if self.engine == "postgres" else ""
        self.query(f"DROP DATABASE {self.name}{force}", on=self.admin)
        self.admin.close()


@pytest.fixture(params=sorted(SERVERS))
def server(request):
    url = SERVERS[request.param]
    if not url:
        pytest.skip(f"no {request.param} server is set")
    made = Server(request.param, url)
    yield made
    made.close()


def _sync(sink: SqlSchemaSink, migrations: dict, commit: str = "a" * 40, definitions: dict | None = None) -> dict:
    data = {"migrations": migrations, **({"definitions": definitions} if definitions else {})}
    try:
        return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="sql",
                          env="production", repo="acme/shop", branch="main", commit_sha=commit, file_path=FILE)
    finally:
        sink.close()


USERS = {"sql": "CREATE TABLE users (id int PRIMARY KEY, email varchar(255) NOT NULL)"}
PHONE = {"sql": "ALTER TABLE users ADD COLUMN phone varchar(32)"}


def test_migrations_run_once_and_read_back_as_the_file(server):
    migrations = {"0001_init": USERS, "0002_phone": PHONE}
    assert _sync(server.sink(), {"0001_init": USERS})["written"] == 1
    assert _sync(server.sink(), migrations)["note"] == "applied migration 0002_phone"
    again = _sync(server.sink(), migrations)
    assert (again["written"], again["unchanged"], again["note"]) == (0, 2, "")
    assert server.tables() == {"users", "vartrack_schema_history"}

    flat = transformer._flatten({"migrations": migrations})
    sink = server.sink()
    assert sink.read_values(flat, "sql", "production") == flat
    assert sink.plan({"migrations": {**migrations, "0003_new": {"sql": "SELECT 1"}}}, "production", FILE)["plan"] == [
        "apply migration 0003_new"]
    sink.close()


def test_an_edited_migration_is_refused_and_a_removed_one_reported(server):
    _sync(server.sink(), {"0001_init": USERS, "0002_phone": PHONE})
    with pytest.raises(SqlSyncError, match="0002_phone was edited"):
        _sync(server.sink(), {"0001_init": USERS, "0002_phone": {"sql": PHONE["sql"] + "0"}, "0003_t": {
            "sql": "CREATE TABLE never (i int)"}})
    assert "never" not in server.tables()
    assert _sync(server.sink(), {"0001_init": USERS})["note"] == (
        "migration 0002_phone was removed from Git, and stays applied")


def test_a_failed_migration_stops_the_file_and_the_earlier_ones_stay(server):
    broken = {"0001_init": USERS, "0002_broken": {"sql": "ALTER TABLE nobody ADD COLUMN x int"},
              "0003_after": {"sql": "CREATE TABLE after_it (i int)"}}
    with pytest.raises(SqlSyncError, match="applied 1 of 3, failed at 0002_broken") as failure:
        _sync(server.sink(), broken)
    assert push_attempts.is_passing(failure.value) is False
    assert server.tables() == {"users", "vartrack_schema_history"}
    assert server.query("SELECT count(*) FROM vartrack_schema_history WHERE id = '0002_broken'")[0][0] == 0


def test_a_change_of_data_is_undone_with_the_failure_that_follows_it(server):
    _sync(server.sink(), {"0001_init": USERS})
    if server.engine == "postgres":
        migration = {"sql": "INSERT INTO users VALUES (1, 'a'); INSERT INTO users VALUES (1, 'b')"}
    else:
        migration = {"sql": "INSERT INTO users VALUES (1, 'a'), (1, 'b')"}
    with pytest.raises(SqlSyncError):
        _sync(server.sink(), {"0001_init": USERS, "0002_data": migration})
    assert server.query("SELECT count(*) FROM users")[0][0] == 0


def test_a_statement_postgres_refuses_in_a_transaction_runs_outside_one(server):
    if server.engine != "postgres":
        pytest.skip("Postgres only")
    index = {"sql": "CREATE INDEX CONCURRENTLY users_email ON users (email)"}
    with pytest.raises(SqlSyncError, match="cannot run inside a transaction block"):
        _sync(server.sink(), {"0001_init": USERS, "0002_index": index})
    assert _sync(server.sink(), {"0001_init": USERS, "0002_index": {**index, "transaction": False}})["written"] == 1


def test_two_syncs_of_one_database_do_not_run_together(server):
    holder = server.connect(server.name)
    if server.engine == "postgres":
        import hashlib
        key = int.from_bytes(hashlib.sha256(b"vartrack:vartrack_schema_history").digest()[:8], "big", signed=True)
        server.query("SELECT pg_advisory_lock(%s)", (key,), on=holder)
    else:
        server.query("SELECT GET_LOCK(%s, 1)", (f"vartrack:{server.name}.vartrack_schema_history",), on=holder)
    with pytest.raises(SqlBusy) as failure:
        _sync(server.sink(lock_timeout=1), {"0001_init": USERS})
    assert push_attempts.is_passing(failure.value) is True
    holder.close()                                   # a session that ends frees its lock
    assert _sync(server.sink(lock_timeout=10), {"0001_init": USERS})["written"] == 1


def test_a_sync_of_one_database_does_not_wait_for_another_on_the_same_server(server):
    """MySQL's named locks are the server's, not a database's: the name has to say which database."""
    other = Server(server.engine, SERVERS[server.engine])
    slow = "SELECT pg_sleep(8)" if server.engine == "postgres" else "SELECT SLEEP(8)"
    first = threading.Thread(target=_sync, args=(server.sink(), {"0001_slow": {"sql": slow}}))
    first.start()
    try:
        deadline = time.monotonic() + 30
        while not server.running("leep(8"):
            assert time.monotonic() < deadline, "the slow migration never started"
            time.sleep(0.1)
        assert _sync(other.sink(lock_timeout=1), {"0001_init": USERS})["written"] == 1
    finally:
        first.join()
        other.close()


def test_a_migration_that_runs_too_long_is_stopped_and_not_tried_again(server):
    slow = "SELECT pg_sleep(30)" if server.engine == "postgres" else "DO SLEEP(30)"
    started = time.monotonic()
    with pytest.raises(SqlSyncError) as failure:
        _sync(server.sink(statement_timeout=7, lock_timeout=1), {"0001_slow": {"sql": slow}})
    assert time.monotonic() - started < 20
    assert push_attempts.is_passing(failure.value) is False
    time.sleep(1)
    assert server.running("sleep(30)") == 0          # not left running on the server


def test_a_change_made_by_hand_is_reported(server):
    _sync(server.sink(), {"0001_init": USERS})
    assert _sync(server.sink(), {"0001_init": USERS})["note"] == ""
    server.query("ALTER TABLE users ADD COLUMN by_hand int")
    assert "changed outside varTrack" in _sync(server.sink(), {"0001_init": USERS})["note"]
    sink = server.sink()
    assert sink.unmanaged("production") == [("users.by_hand", "column added outside varTrack")]
    sink.close()


ORDERS = {"sql": "CREATE TABLE orders (id int PRIMARY KEY, user_id int NOT NULL, created varchar(32), "
                 "CONSTRAINT orders_user FOREIGN KEY (user_id) REFERENCES users (id))"}
ORDERS_INDEX = {"sql": "CREATE INDEX orders_created ON orders (created)", "transaction": False}
FIRST = {"0001_init": USERS, "0002_orders": ORDERS, "0003_index": ORDERS_INDEX}


def _unmanaged(server) -> list:
    sink = server.sink()
    try:
        return sink.unmanaged("production")
    finally:
        sink.close()


def test_a_column_added_by_hand_is_named(server):
    _sync(server.sink(), FIRST)
    assert _unmanaged(server) == []
    server.query("ALTER TABLE users ADD COLUMN nickname varchar(40)")
    assert _unmanaged(server) == [("users.nickname", "column added outside varTrack")]


def test_an_index_dropped_by_hand_is_named(server):
    _sync(server.sink(), FIRST)
    drop = "DROP INDEX orders_created" if server.engine == "postgres" else "DROP INDEX orders_created ON orders"
    server.query(drop)
    name = "orders_created" if server.engine == "postgres" else "orders.orders_created"
    assert _unmanaged(server) == [(name, "index dropped outside varTrack")]


def test_a_column_retyped_by_hand_says_from_what_to_what(server):
    _sync(server.sink(), FIRST)
    if server.engine == "postgres":
        server.query("ALTER TABLE users ALTER COLUMN email TYPE text")
        said = "column changed outside varTrack: character varying(255) → text"
    else:
        server.query("ALTER TABLE users MODIFY email text NOT NULL")
        said = "column changed outside varTrack: varchar(255) → text"
    assert _unmanaged(server) == [("users.email", said)]


def test_a_constraint_and_a_table_dropped_by_hand_are_named_once_each(server):
    _sync(server.sink(), FIRST)
    server.query("ALTER TABLE orders DROP CONSTRAINT orders_user" if server.engine == "postgres"
                 else "ALTER TABLE orders DROP FOREIGN KEY orders_user")
    assert _unmanaged(server) == [("orders.orders_user", "constraint dropped outside varTrack")]
    server.query("DROP TABLE orders")
    assert _unmanaged(server) == [("orders", "table dropped outside varTrack")]


def test_a_view_is_not_part_of_the_shape(server):
    _sync(server.sink(), FIRST)
    server.query("CREATE VIEW recent_orders AS SELECT id FROM orders")
    assert _unmanaged(server) == []


def test_a_table_of_config_values_is_not_part_of_the_shape(server):
    """A database holding both halves: the values table changes with every sync of the values datasource."""
    _sync(server.sink(), FIRST)
    server.query("CREATE TABLE vartrack_config (_vt_id char(64) PRIMARY KEY, value text)")
    server.query("CREATE INDEX vartrack_config_value ON vartrack_config (value(20))" if server.engine == "mysql"
                 else "CREATE INDEX vartrack_config_value ON vartrack_config (value)")
    server.query("INSERT INTO vartrack_config VALUES ('a', 'b')")
    assert _unmanaged(server) == []
    server.query("CREATE TABLE not_config (id int PRIMARY KEY)")
    assert _unmanaged(server) == [("not_config", "table added outside varTrack")]


def test_an_index_that_is_not_valid_is_named(server):
    if server.engine != "postgres":
        pytest.skip("a failed CREATE INDEX CONCURRENTLY is a Postgres thing")
    _sync(server.sink(), FIRST)
    server.query("INSERT INTO users (id, email) VALUES (1, 'a@x'), (2, 'a@x')")
    with pytest.raises(Exception):
        server.query("CREATE UNIQUE INDEX CONCURRENTLY users_email_once ON users (email)")    # leaves an invalid one
    assert ("users_email_once", "index is not valid") in _unmanaged(server)


def test_a_database_that_is_not_there_is_something_passing(server):
    with pytest.raises(ConnectionError) as failure:
        _sync(SqlSchemaSink(settings=Settings.of("sql", **server.settings(port=1, connect_timeout_ms=1000))),
              {"0001_init": USERS})
    assert push_attempts.is_passing(failure.value) is True
    assert server.login["password"] not in str(failure.value)


def test_a_worker_killed_in_the_middle_of_a_migration_leaves_it_to_run_once(server):
    server.query("CREATE TABLE marks (i int)")
    if server.engine == "postgres":
        sql = "INSERT INTO marks VALUES (1); SELECT pg_sleep(6)"
    else:
        sql = "INSERT INTO marks SELECT 1 FROM (SELECT SLEEP(6)) AS s"
    migrations = {"0001_mark": {"sql": sql}}
    worker = textwrap.dedent(f"""
        from app.pipeline import transformer
        from app.pipeline.sinks.settings import Settings
        from app.pipeline.sinks.sql_schema import SqlSchemaSink

        data = {{"migrations": {migrations!r}}}
        sink = SqlSchemaSink(settings=Settings.of("sql", **{json.loads(json.dumps(server.settings(schema_fingerprint=False)))!r}))
        sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="sql",
                   env="production", repo="acme/shop", branch="main", commit_sha="a" * 40, file_path={FILE!r})
    """)
    process = subprocess.Popen([sys.executable, "-c", worker],
                               env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    try:
        deadline = time.monotonic() + 30
        while not server.running("marks") and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert server.running("marks") == 1, "the migration did not start"
    finally:
        process.kill()
        process.wait()

    # The task is delivered again. While the killed worker's session still runs, its lock holds this one off.
    deadline = time.monotonic() + 30
    while True:
        try:
            _sync(server.sink(lock_timeout=1, schema_fingerprint=False), migrations)
            break
        except SqlBusy:
            assert time.monotonic() < deadline
    assert _sync(server.sink(schema_fingerprint=False), migrations)["written"] == 0
    assert server.query("SELECT count(*) FROM marks")[0][0] == 1
    assert server.query("SELECT count(*) FROM vartrack_schema_history WHERE id = '0001_mark'")[0][0] == 1


def test_one_rule_changes_a_database_for_each_environment(server):
    """destination_template names the database: staging has the second migration, production not yet."""
    names = {env: f"{server.name}_{env}" for env in ("staging", "production")}
    for name in names.values():
        server.query(f"CREATE DATABASE {name}", on=server.admin)
    try:
        def sync(env: str, migrations: dict) -> dict:
            sink = SqlSchemaSink(settings=Settings.of("sql", **server.settings()),
                           rule_config={"platform": "gh", "datasource": "sql",
                                        "destination_template": f"{server.name}_{{env}}"})
            data = {"migrations": migrations}
            try:
                return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="sql",
                                  env=env, repo="acme/shop", branch="main", commit_sha="a" * 40, file_path=FILE)
            finally:
                sink.close()

        assert sync("staging", {"0001_init": USERS, "0002_phone": PHONE})["written"] == 2
        assert sync("production", {"0001_init": USERS})["written"] == 1

        def columns(database: str) -> set[str]:
            conn = server.connect(database)
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'users' "
                                   "AND table_schema = " + ("'public'" if server.engine == "postgres" else f"'{database}'"))
                    return {r[0] for r in cursor.fetchall()}
            finally:
                conn.close()

        assert columns(names["staging"]) == {"id", "email", "phone"}
        assert columns(names["production"]) == {"id", "email"}
        assert sync("production", {"0001_init": USERS, "0002_phone": PHONE})["note"] == "applied migration 0002_phone"
        assert "users" not in server.tables()                     # the datasource's own database is untouched
    finally:
        for name in names.values():
            force = " WITH (FORCE)" if server.engine == "postgres" else ""
            server.query(f"DROP DATABASE {name}{force}", on=server.admin)


# ── What a step leaves, and a database that is already live ──────────────────

OLD = {"0001_init": {**USERS, "leaves": {"tables": ["users"], "columns": ["users.id", "users.email"]}},
       "0002_orders": {"sql": "CREATE TABLE orders (id int PRIMARY KEY, user_id int)",
                       "leaves": {"tables": ["orders"]}},
       "0003_phone": {**PHONE, "leaves": {"columns": ["users.phone"]}}}


def _built_by_hand(server) -> None:
    server.query(USERS["sql"])
    server.query("CREATE TABLE orders (id int PRIMARY KEY, user_id int)")


def _rows(server) -> dict:
    return {r[0]: r[1] for r in server.query("SELECT id, how FROM vartrack_schema_history WHERE id <> '_fingerprint'")}


def test_a_database_built_by_hand_is_refused_with_its_shape_and_then_taken_over(server):
    _built_by_hand(server)
    with pytest.raises(SqlSyncError, match="already holds 2 tables and no varTrack history") as refused:
        _sync(server.sink(), OLD)
    assert "vartrack_schema_history" not in server.tables()                  # nothing was changed
    import re
    shape = re.search(r'shape: "([0-9a-f]{64})"', str(refused.value)).group(1)
    adopt = {"adopt": {"production": {"through": "0002_orders", "shape": shape}}}

    result = _sync(server.sink(adopt), OLD)
    assert result["written"] == 1
    assert result["note"] == "adopted migrations 0001_init to 0002_orders; applied migration 0003_phone"
    assert _rows(server) == {"0001_init": "adopted", "0002_orders": "adopted", "0003_phone": "ran"}
    assert "phone" in {r[0] for r in server.query(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'users'")}
    sink = server.sink(adopt)
    assert sink.unmanaged("production") == []
    assert sink.plan({"migrations": OLD}, "production", FILE)["reports"] == [
        "adopt is done: it can be removed from the rule"]
    sink.close()
    assert _sync(server.sink(), OLD)["note"] == ""                           # and the rule no longer needs it


def test_a_database_that_changed_after_adopt_was_written_is_refused(server):
    _built_by_hand(server)
    with pytest.raises(SqlSyncError) as refused:
        _sync(server.sink(), OLD)
    import re
    shape = re.search(r'shape: "([0-9a-f]{64})"', str(refused.value)).group(1)
    server.query("ALTER TABLE orders ADD COLUMN by_hand int")
    with pytest.raises(SqlSyncError, match="changed since adopt was written: its shape is now [0-9a-f]{64}"):
        _sync(server.sink({"adopt": {"production": {"through": "0002_orders", "shape": shape}}}), OLD)
    assert "vartrack_schema_history" not in server.tables()


def test_a_step_done_by_hand_is_found_and_one_half_done_stops_the_file(server):
    _sync(server.sink(), {"0001_init": {**USERS, "leaves": {"tables": ["users"]}}})
    server.query("ALTER TABLE users ADD COLUMN first_name varchar(20)")
    split = {"sql": "ALTER TABLE users ADD COLUMN first_name varchar(20)",
             "leaves": {"columns": ["users.first_name"]}}
    result = _sync(server.sink(schema_fingerprint=False), {"0001_init": USERS, "0002_first": split})
    assert result["note"] == "found migration 0002_first: column users.first_name is already there"
    assert _rows(server)["0002_first"] == "found"

    both = {"sql": "ALTER TABLE users ADD COLUMN a int", "leaves": {"columns": ["users.first_name", "users.a"]}}
    with pytest.raises(SqlSyncError, match="migration 0003_both is half done: column users.first_name is there, "
                                           "column users.a is not there"):
        _sync(server.sink(schema_fingerprint=False), {"0001_init": USERS, "0002_first": split, "0003_both": both})


def test_a_step_that_leaves_nothing_is_not_recorded_and_on_postgres_not_run_at_all(server):
    _sync(server.sink(), {"0001_init": USERS})
    lying = {"sql": "ALTER TABLE users ADD COLUMN phone varchar(32)", "leaves": {"columns": ["users.nickname"]}}
    with pytest.raises(SqlSyncError, match="column users.nickname is not there after it ran"):
        _sync(server.sink(), {"0001_init": USERS, "0002_lying": lying})
    assert "0002_lying" not in _rows(server)
    phone = server.query("SELECT count(*) FROM information_schema.columns WHERE table_name = 'users' "
                         "AND column_name = 'phone'")[0][0]
    assert phone == (0 if server.engine == "postgres" else 1)           # MySQL commits a schema statement by itself


def test_a_step_that_removes_is_checked_before_and_after(server):
    _sync(server.sink(), {"0001_init": USERS, "0002_orders": {"sql": "CREATE TABLE legacy (id int)"}})
    drop = {"sql": "DROP TABLE legacy", "destructive": True, "removes": {"tables": ["legacy"]}}
    result = _sync(server.sink(), {"0001_init": USERS, "0002_orders": {"sql": "CREATE TABLE legacy (id int)"},
                                   "0003_drop": drop})
    assert result["note"] == "applied migration 0003_drop"
    assert "legacy" not in server.tables()


def test_an_index_that_is_not_valid_is_half_done_and_a_valid_one_is_found(server):
    if server.engine != "postgres":
        pytest.skip("an invalid index is a Postgres thing")
    _sync(server.sink(), {"0001_init": USERS})
    server.query("INSERT INTO users (id, email) VALUES (1, 'a@x'), (2, 'a@x')")
    with pytest.raises(Exception):
        server.query("CREATE UNIQUE INDEX CONCURRENTLY users_email_once ON users (email)")
    once = {"sql": "CREATE UNIQUE INDEX CONCURRENTLY users_email_once ON users (email)", "transaction": False,
            "leaves": {"indexes": ["users_email_once"]}}
    with pytest.raises(SqlSyncError, match="half done: index users_email_once is there and not valid"):
        _sync(server.sink(schema_fingerprint=False), {"0001_init": USERS, "0002_once": once})
    server.query("DROP INDEX users_email_once")
    server.query("DELETE FROM users WHERE id = 2")
    assert _sync(server.sink(), {"0001_init": USERS, "0002_once": once})["note"] == "applied migration 0002_once"


# ── Definitions ───────────────────────────────────────────────────────────────────────────────────────────

ACTIVE = {"view": "SELECT id, email FROM users WHERE email <> ''"}
BIG = {"view": "SELECT id FROM users WHERE id > 100", "uses": ["active_users"]}
TABLES = {"0001_init": USERS}


def _view_text(server, name: str) -> str | None:
    if server.engine == "postgres":
        rows = server.query("SELECT pg_get_viewdef(c.oid, true) FROM pg_class c WHERE c.relname = %s "
                            "AND c.relkind = 'v'", (name,))
    else:
        rows = server.query("SELECT view_definition FROM information_schema.views WHERE table_schema = %s "
                            "AND table_name = %s", (server.name, name))
    return rows[0][0] if rows else None


def _defined(server) -> dict:
    return {r[0]: r[1:] for r in server.query(
        "SELECT id, how, seen_sha256 FROM vartrack_schema_history WHERE id LIKE 'definition:%'")}


def test_a_view_is_made_recorded_with_what_the_database_holds_and_made_again_when_git_changes_it(server):
    first = _sync(server.sink(), TABLES, definitions={"active_users": ACTIVE, "big_users": BIG})
    assert first["note"] == "applied migration 0001_init; created view active_users; created view big_users"
    assert _view_text(server, "active_users") and _view_text(server, "big_users")
    import hashlib
    held = _defined(server)
    assert held["definition:active_users"] == (
        "defined", hashlib.sha256(_view_text(server, "active_users").encode()).hexdigest())
    assert _sync(server.sink(), TABLES, definitions={"active_users": ACTIVE, "big_users": BIG})["written"] == 0
    wider = {"view": "SELECT id, email, id AS twice FROM users"}
    second = _sync(server.sink(), TABLES, definitions={"active_users": wider, "big_users": BIG})
    assert second["note"] == "replaced view active_users"
    assert "twice" in _view_text(server, "active_users")


def test_a_view_changed_by_hand_is_reported_and_self_heal_puts_it_back(server):
    definitions = {"active_users": ACTIVE}
    _sync(server.sink(), TABLES, definitions=definitions)
    server.query("CREATE OR REPLACE VIEW active_users AS SELECT id, email FROM users")
    sink = server.sink()
    data = {"migrations": TABLES, "definitions": definitions}
    try:
        assert sink.unmanaged("production", list(transformer._flatten(data))) == [
            ("active_users", "view changed outside varTrack")]
    finally:
        sink.close()
    assert _sync(server.sink(), TABLES, definitions=definitions)["written"] == 0
    assert _sync(server.sink({"self_heal": True}), TABLES, definitions=definitions)["note"] == "replaced view active_users"
    sink = server.sink()
    try:
        assert sink.unmanaged("production", list(transformer._flatten(data))) == []
    finally:
        sink.close()


def test_a_definition_that_fails_leaves_the_ones_before_it_on_mysql_and_none_on_postgres(server):
    definitions = {"active_users": ACTIVE, "broken": {"view": "SELECT id FROM no_such_table"}}
    with pytest.raises(SqlSyncError, match="no_such_table") as failure:
        _sync(server.sink(), TABLES, definitions=definitions)
    if server.engine == "postgres":
        assert _view_text(server, "active_users") is None and "already made" not in str(failure.value)
    else:
        assert _view_text(server, "active_users") is not None
        assert "already made: create view active_users" in str(failure.value)


def test_prune_drops_a_view_git_no_longer_has_and_not_one_that_something_else_uses(server):
    rule = {"prune": True}
    _sync(server.sink(rule), TABLES, definitions={"active_users": ACTIVE, "big_users": BIG})
    assert _sync(server.sink(rule), TABLES, definitions={"active_users": ACTIVE})["note"] == "dropped view big_users"
    assert _view_text(server, "big_users") is None and "definition:big_users" not in _defined(server)
    server.query("CREATE VIEW by_hand AS SELECT id FROM active_users")
    if server.engine == "postgres":       # MySQL lets a view go that another is made over
        with pytest.raises(SqlSyncError, match="view active_users is not in Git, and something still depends on it"):
            _sync(server.sink(rule), TABLES, definitions={})
        assert _view_text(server, "active_users") is not None


def test_a_migration_that_drops_a_view_is_followed_by_its_definition_in_the_same_sync(server):
    _sync(server.sink(), TABLES, definitions={"active_users": ACTIVE})
    drop = {"sql": "DROP VIEW active_users", "destructive": True, "removes": {"views": ["active_users"]}}
    result = _sync(server.sink(), {**TABLES, "0002_drop": drop}, definitions={"active_users": ACTIVE})
    assert result["note"].startswith("applied migration 0002_drop; created view active_users")
    assert _view_text(server, "active_users")


def test_a_view_whose_columns_change_is_made_again_with_the_view_over_it(server):
    if server.engine != "postgres":
        pytest.skip("MySQL replaces a view whatever its columns")
    _sync(server.sink(), TABLES, definitions={"active_users": ACTIVE, "big_users": BIG})
    fewer = {"view": "SELECT id FROM users"}
    result = _sync(server.sink(), TABLES, definitions={"active_users": fewer, "big_users": BIG})
    assert result["note"] == "replaced view active_users (and big_users, which use it)"
    assert "email" not in _view_text(server, "active_users")


def test_a_view_that_something_which_is_not_a_definition_uses_is_not_dropped_to_change_its_columns(server):
    if server.engine != "postgres":
        pytest.skip("MySQL replaces a view whatever its columns")
    _sync(server.sink(), TABLES, definitions={"active_users": ACTIVE})
    server.query("CREATE VIEW by_hand AS SELECT id FROM active_users")
    with pytest.raises(SqlSyncError, match="active_users changes its columns.*not a definition depends on it"):
        _sync(server.sink(), TABLES, definitions={"active_users": {"view": "SELECT id FROM users"}})
    assert "email" in _view_text(server, "active_users")                  # nothing was dropped


FUNCTION = ("CREATE OR REPLACE FUNCTION order_total(o bigint) RETURNS numeric LANGUAGE sql STABLE "
            "AS $$ SELECT o * {n}::numeric; $$")


def test_a_function_is_made_replaced_and_dropped_on_postgres(server):
    if server.engine != "postgres":
        pytest.skip("MySQL has views only")
    rule = {"prune": True}
    _sync(server.sink(rule), TABLES, definitions={"order_total": {"function": FUNCTION.format(n=2)}})
    assert server.query("SELECT order_total(5)")[0][0] == 10
    result = _sync(server.sink(rule), TABLES, definitions={"order_total": {"function": FUNCTION.format(n=3)}})
    assert result["note"] == "replaced function order_total" and server.query("SELECT order_total(5)")[0][0] == 15
    assert _sync(server.sink(rule), TABLES, definitions={})["note"] == "dropped function order_total"
    assert server.query("SELECT count(*) FROM pg_proc WHERE proname = 'order_total'")[0][0] == 0


def test_a_function_definition_is_refused_on_mysql(server):
    if server.engine != "mysql":
        pytest.skip("a function is Postgres's")
    with pytest.raises(SqlSyncError, match="a function definition is for Postgres"):
        _sync(server.sink(), TABLES, definitions={"order_total": {"function": FUNCTION.format(n=2)}})
    assert "vartrack_schema_history" not in server.tables()


def test_a_dry_run_of_a_file_creates_nothing_in_the_database(server):
    sink = server.sink()
    data = {"migrations": {"0001_init": USERS}, "definitions": {"active_users": ACTIVE}}
    try:
        report = sink.plan(data, "production", FILE)
    finally:
        sink.close()
    assert report["plan"] == ["apply migration 0001_init", "create view active_users"] and report["problems"] == []
    assert server.tables() == set()                                        # not even the history table


def test_production_waits_for_staging_in_a_database_of_its_own(server):
    names = {env: f"{server.name}_{env}" for env in ("staging", "production")}
    for name in names.values():
        server.query(f"CREATE DATABASE {name}", on=server.admin)
    rule = {"destination_template": f"{server.name}_{{env}}", "after": {"production": "staging"},
            "branch_map": {"develop": "staging", "main": "production"}}

    def sync(env: str, migrations: dict) -> dict:
        sink = server.sink(rule)
        data = {"migrations": migrations}
        try:
            return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="sql",
                              env=env, repo="acme/shop", branch="main", commit_sha="a" * 40, file_path=FILE)
        finally:
            sink.close()

    try:
        held = sync("production", {"0001_init": USERS})
        assert held["written"] == 0 and held["waiting"] == (
            "waiting for staging: migration 0001_init is not applied there yet")
        production = server.connect(names["production"])
        try:
            assert server.query("SELECT count(*) FROM information_schema.tables WHERE table_schema IN ('public', %s)",
                                (names["production"],), on=production)[0][0] == 0      # not even the history table
        finally:
            production.close()
        assert sync("staging", {"0001_init": USERS})["written"] == 1
        assert sync("production", {"0001_init": USERS})["written"] == 1
        assert "waiting" not in sync("production", {"0001_init": USERS})
    finally:
        for name in names.values():
            force = " WITH (FORCE)" if server.engine == "postgres" else ""
            server.query(f"DROP DATABASE IF EXISTS {name}{force}", on=server.admin)


def test_a_migration_on_a_table_with_many_rows_is_warned_about_by_the_servers_own_estimate(server):
    server.query("CREATE TABLE users (id int PRIMARY KEY, age int)")
    for start in range(0, 60, 20):
        server.query("INSERT INTO users (id, age) VALUES " + ", ".join(f"({i}, 1)" for i in range(start, start + 20)))
    server.query("ANALYZE TABLE users" if server.engine == "mysql" else "ANALYZE users")
    sql = ("ALTER TABLE users MODIFY age bigint NOT NULL" if server.engine == "mysql"
           else "ALTER TABLE users ALTER COLUMN age SET NOT NULL")
    sink = server.sink(schema_fingerprint=False, large_table_rows=10)
    try:
        reports = sink.plan({"migrations": {"0001_age": {"sql": sql}}}, "production", FILE)["reports"]
    finally:
        sink.close()
    assert len(reports) == 1 and reports[0].startswith("migration 0001_age ") and "users has about 60 rows here" in reports[0]
    quiet = server.sink(schema_fingerprint=False)
    try:
        assert quiet.plan({"migrations": {"0001_age": {"sql": sql}}}, "production", FILE)["reports"] == []
    finally:
        quiet.close()


def test_two_databases_of_one_rule_are_compared_by_their_history_and_their_shape(server):
    from app.pipeline import environment_compare as compare

    names = {env: f"{server.name}_{env}" for env in ("staging", "production")}
    for name in names.values():
        server.query(f"CREATE DATABASE {name}", on=server.admin)
    rule = {"destination_template": f"{server.name}_{{env}}",
            "branch_map": {"develop": "staging", "main": "production"}}

    def sync(env: str, migrations: dict) -> None:
        sink = server.sink(rule)
        data = {"migrations": migrations}
        try:
            sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="sql", env=env,
                       repo="acme/shop", branch="main", commit_sha="a" * 40, file_path=FILE)
        finally:
            sink.close()

    def held(env: str) -> dict:
        sink = server.sink(rule)
        try:
            return sink.contents(env)
        finally:
            sink.close()

    try:
        sync("staging", {"0001_init": USERS, "0002_phone": PHONE})
        sync("production", {"0001_init": USERS})
        said = [d["message"] for d in compare.differences("staging", held("staging"), "production", held("production"))]
        assert said == ["migration 0002_phone is in staging and not in production",
                        "column users.phone is in staging and not in production"]
        sync("production", {"0001_init": USERS, "0002_phone": PHONE})
        assert compare.report("staging", held("staging"), "production", held("production"))["same"] is True
    finally:
        for name in names.values():
            force = " WITH (FORCE)" if server.engine == "postgres" else ""
            server.query(f"DROP DATABASE IF EXISTS {name}{force}", on=server.admin)


def test_the_history_says_how_each_step_came_to_be_and_how_long_it_took(server):
    assert server.sink().history("production") == {"rows": [], "total": 0, "shape": None}      # no table yet
    _built_by_hand(server)
    with pytest.raises(SqlSyncError) as refused:
        _sync(server.sink(), OLD)
    import re
    shape = re.search(r'shape: "([0-9a-f]{64})"', str(refused.value)).group(1)
    adopt = {"adopt": {"production": {"through": "0002_orders", "shape": shape}}}
    _sync(server.sink(adopt), OLD, commit="c" * 40, definitions={"active_users": ACTIVE})
    sink = server.sink()
    try:
        found = sink.history("production", 10)
        assert found["total"] == 4 and found["shape"]["commit"] == "c" * 40 and found["shape"]["appliedAt"].endswith("Z")
        by_label = {r["label"]: r for r in found["rows"]}
        assert {label: (r["kind"], r["how"]) for label, r in by_label.items()} == {
            "0001_init": ("migration", "adopted"), "0002_orders": ("migration", "adopted"),
            "0003_phone": ("migration", "ran"), "view active_users": ("definition", "defined")}
        assert by_label["0003_phone"]["commit"] == "c" * 40 and by_label["0003_phone"]["file"] == FILE
        assert by_label["0003_phone"]["tookMs"] >= 0 and len(by_label["0003_phone"]["sha256"]) == 64
        assert by_label["0003_phone"]["id"] == "0003_phone" and by_label["view active_users"]["id"].startswith("definition:")
        assert len(sink.history("production", 2)["rows"]) == 2 and sink.history("production", 2)["total"] == 4
    finally:
        sink.close()


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.strip().splitlines()]


def test_a_view_changed_by_hand_shows_as_the_database_made_it_and_as_it_is_now(server):
    _sync(server.sink(), TABLES, definitions={"active_users": ACTIVE})
    sink = server.sink()
    try:
        same = sink.definition_change("production", "active_users")
        assert same["state"] == "same" and same["madeAs"] == same["now"] and "WHERE" in same["madeAs"].upper()
        assert same["git"] == ACTIVE["view"]                          # Git's own words, which the database rewrites
        server.query("CREATE OR REPLACE VIEW active_users AS SELECT id, email FROM users WHERE id > 100")
        changed = sink.definition_change("production", "active_users")
        assert changed["state"] == "changed" and changed["madeAs"] == same["madeAs"] and changed["now"] != same["madeAs"]
        assert "100" in changed["now"] and "100" not in changed["madeAs"]
        # the same database wording on both sides: the lines that differ are the ones the hand changed
        differing = [line for line in _lines(changed["now"]) if line not in _lines(changed["madeAs"])]
        assert differing and all("<>" in line or "100" in line or "WHERE" in line.upper() or "email" in line
                                 for line in differing)
        server.query("DROP VIEW active_users")
        assert sink.definition_change("production", "active_users")["state"] == "dropped"
        assert sink.definition_change("production", "users") is None
    finally:
        sink.close()


def test_a_function_changed_by_hand_shows_as_the_database_made_it_and_as_it_is_now(server):
    if server.engine != "postgres":
        pytest.skip("MySQL has views only")
    _sync(server.sink(), TABLES, definitions={"order_total": {"function": FUNCTION.format(n=2)}})
    server.query(FUNCTION.format(n=5))
    sink = server.sink()
    try:
        changed = sink.definition_change("production", "order_total")
        assert (changed["kind"], changed["state"]) == ("function", "changed")
        assert "* 5" in changed["now"] and "* 2" in changed["madeAs"]
    finally:
        sink.close()

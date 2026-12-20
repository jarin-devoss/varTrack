"""
tests/integration/test_sql_sink_databases.py

The SQL sink that stores config values (a row for each key, or for each file), against real Postgres and MySQL: the
statements the unit tests (tests/unit/test_sql_sink.py) only record, one transaction for an environment, the rows a
write leaves alone, and the signal a change sends.

Skipped unless VARTRACK_TEST_POSTGRES or VARTRACK_TEST_MYSQL names a server to use, as a user who may create
databases (a throwaway server: databases named vt_test_* are created and dropped), as for the structure sink in
tests/integration/test_sql_schema_sink_databases.py.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from urllib.parse import urlsplit

import pytest

from app.pipeline import transformer
from app.pipeline.sinks.settings import Settings
from app.pipeline.sinks.sql import SqlSink, row_id
from app.pipeline.sinks.sql_schema import SqlSyncError
from app.utils.enums.sync_mode import SyncMode

SERVERS = {"postgres": os.environ.get("VARTRACK_TEST_POSTGRES", ""),
           "mysql": os.environ.get("VARTRACK_TEST_MYSQL", "")}
FILE = "config/production.yaml"
ENV = "production"


class Server:
    """A database made for one test, and a connection of the test's own to it."""

    def __init__(self, engine: str, url: str):
        self.engine = engine
        parts = urlsplit(url)
        self.login = {"host": parts.hostname, "port": parts.port, "user": parts.username, "password": parts.password}
        self.name = f"vt_test_{uuid.uuid4().hex[:8]}"
        self.admin = self.connect(parts.path.lstrip("/"))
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

    def q(self, name: str) -> str:
        return f'"{name}"' if self.engine == "postgres" else f"`{name}`"

    def settings(self, **more) -> dict:
        return {"engine": self.engine, "host": self.login["host"], "port": self.login["port"],
                "database": self.name, "username": self.login["user"], "password": self.login["password"], **more}

    def sink(self, rule: dict | None = None, **more) -> SqlSink:
        # How values are stored is the rule's to say, not the server's.
        strategy = {"update_strategy": more.pop("update_strategy")} if "update_strategy" in more else {}
        return SqlSink(settings=Settings.of("sql", **self.settings(**more)), tenant_id="acme",
                       rule_config={"platform": "gh", "datasource": "sql-config", **strategy, **(rule or {})})

    def rows(self, table: str = "vartrack_config", where: str = "") -> dict[str, str]:
        """{key: value} of the table's key rows, read by the test's own connection."""
        found = self.query(f"SELECT {self.q('key')}, {self.q('value')} FROM {self.q(table)} "
                           f"WHERE {self.q('key')} IS NOT NULL {where}")
        return {k: v for k, v in found}

    def count(self, table: str = "vartrack_config") -> int:
        return self.query(f"SELECT count(*) FROM {self.q(table)}")[0][0]

    def stamps(self, table: str = "vartrack_config") -> dict[str, tuple]:
        found = self.query(f"SELECT {self.q('key')}, {self.q('_vt_commit')}, {self.q('_vt_updated_at')} "
                           f"FROM {self.q(table)} WHERE {self.q('key')} IS NOT NULL")
        return {k: (c, u) for k, c, u in found}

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


def _write(sink: SqlSink, data: dict, *, env: str = ENV, file_path: str = FILE, commit: str = "a" * 40,
           mode=SyncMode.GIT_SMART_REPAIR, source_text: str = "", commit_it: bool = True) -> dict:
    out = sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=mode, datasource="sql-config",
                     env=env, repo="acme/shop", branch="main", commit_sha=commit, file_path=file_path,
                     tenant_id="acme", source_text=source_text)
    if commit_it:
        out["commit"] = sink.commit(env)
    return out


def _sync(server: Server, data: dict, rule: dict | None = None, **more):
    """One sync of one file, by a sink of its own."""
    sink = server.sink(rule, **{k: v for k, v in more.items() if k in ("update_strategy", "table", "notify_channel")})
    try:
        return _write(sink, data, **{k: v for k, v in more.items() if k not in ("update_strategy", "table",
                                                                             "notify_channel")})
    finally:
        sink.close()


CONFIG = {"database": {"host": "db.internal", "port": 5432}, "cache": {"ttl": 300}}


def test_a_sync_makes_the_table_and_writes_a_row_for_each_key(server):
    out = _sync(server, CONFIG)
    assert out["written"] == 3 and out["unchanged"] == 0 and out["strategy"] == "STRATEGY_KEY_VALUE"
    assert server.rows() == {"database.host": "db.internal", "database.port": "5432", "cache.ttl": "300"}
    stamp = server.query(f"SELECT {server.q('_vt_tenant')}, {server.q('_vt_datasource')}, {server.q('_vt_env')}, "
                         f"{server.q('_vt_managed_by')}, {server.q('_vt_repo')}, {server.q('_vt_branch')}, "
                         f"{server.q('_vt_commit')}, {server.q('_vt_file')} FROM {server.q('vartrack_config')} LIMIT 1")
    assert stamp == [("acme", "sql-config", ENV, "vartrack", "acme/shop", "main", "a" * 12, FILE)]


def test_the_row_is_found_by_the_sha256_of_its_identity(server):
    _sync(server, {"a": {"b": "1"}})
    found = server.query(f"SELECT {server.q('_vt_id')} FROM {server.q('vartrack_config')}")
    assert found == [(row_id("acme", "sql-config", ENV, "key", "a.b"),)]


def test_a_second_sync_of_the_same_file_writes_nothing_and_moves_no_stamp(server):
    _sync(server, CONFIG)
    before = server.stamps()
    time.sleep(0.05)
    out = _sync(server, CONFIG, commit="b" * 40)
    assert (out["written"], out["unchanged"], out["commit"]) == (0, 3, None)
    assert server.stamps() == before                 # not even _vt_commit moved


def test_a_changed_value_is_the_only_row_written(server):
    _sync(server, CONFIG)
    before = server.stamps()
    out = _sync(server, {"database": {"host": "db2.internal", "port": 5432}, "cache": {"ttl": 300}}, commit="b" * 40)
    assert (out["written"], out["unchanged"]) == (1, 2)
    after = server.stamps()
    assert server.rows()["database.host"] == "db2.internal"
    assert after["database.host"][0] == "b" * 12 and after["database.port"] == before["database.port"]


def test_a_value_changed_by_hand_is_put_back(server):
    _sync(server, CONFIG)
    server.query(f"UPDATE {server.q('vartrack_config')} SET {server.q('value')} = 'tampered' "
                 f"WHERE {server.q('key')} = 'cache.ttl'")
    out = _sync(server, CONFIG, commit="b" * 40)
    assert (out["written"], out["unchanged"]) == (1, 2)
    assert server.rows()["cache.ttl"] == "300"


def test_an_explicit_upsert_all_writes_every_row(server):
    _sync(server, CONFIG)
    out = _sync(server, CONFIG, commit="b" * 40, mode=SyncMode.GIT_UPSERT_ALL)
    assert out["written"] == 3
    assert {c for c, _ in server.stamps().values()} == {"b" * 12}


def test_an_update_trigger_fires_only_for_a_row_that_changed(server):
    _sync(server, CONFIG)
    if server.engine == "postgres":
        server.query("CREATE TABLE touched (k text)")
        server.query("CREATE FUNCTION touch() RETURNS trigger LANGUAGE plpgsql AS "
                     "$$ BEGIN INSERT INTO touched VALUES (NEW.key); RETURN NEW; END $$")
        server.query('CREATE TRIGGER t AFTER UPDATE ON "vartrack_config" FOR EACH ROW EXECUTE FUNCTION touch()')
    else:
        server.query("CREATE TABLE touched (k text)")
        server.query("CREATE TRIGGER t AFTER UPDATE ON `vartrack_config` FOR EACH ROW INSERT INTO touched VALUES (NEW.`key`)")
    _sync(server, CONFIG, commit="b" * 40)
    assert server.query("SELECT count(*) FROM touched")[0][0] == 0
    _sync(server, {**CONFIG, "cache": {"ttl": 301}}, commit="c" * 40)
    assert server.query("SELECT k FROM touched") == [("cache.ttl",)]


def test_values_are_data_never_statements(server):
    nasty = "'; DROP TABLE vartrack_config; --"
    _sync(server, {"x": {"note": nasty, "quote": 'say "hi"', "pct": "100%", "back": "a\\b"}})
    assert server.rows() == {"x.note": nasty, "x.quote": 'say "hi"', "x.pct": "100%", "x.back": "a\\b"}


def test_a_key_called_key_or_value_is_no_trouble(server):
    _sync(server, {"key": "k", "value": "v", "select": {"from": "where"}})
    assert server.rows() == {"key": "k", "value": "v", "select.from": "where"}


def test_unicode_survives(server):
    _sync(server, {"greeting": "שלום \U0001F600"})
    assert server.rows() == {"greeting": "שלום \U0001F600"}


def test_a_key_given_as_flat_is_stored_flat_and_read_back_as_git_has_it(server):
    _sync(server, CONFIG, rule={"key_format": "flat"})
    assert set(server.rows()) == {"database_host", "database_port", "cache_ttl"}
    sink = server.sink({"key_format": "flat"})
    try:
        assert sink.read_values(["database.host", "cache.ttl"], "sql-config", ENV) == {
            "database.host": "db.internal", "cache.ttl": "300"}
    finally:
        sink.close()


def test_environments_never_share_rows_even_in_one_table(server):
    _sync(server, {"a": "1"}, env="staging")
    _sync(server, {"a": "2"}, env="production")
    found = server.query(f"SELECT {server.q('_vt_env')}, {server.q('value')} FROM {server.q('vartrack_config')} "
                         f"ORDER BY {server.q('_vt_env')}")
    assert found == [("production", "2"), ("staging", "1")]


def test_a_destination_template_names_a_table_for_each_environment(server):
    rule = {"destination_template": "config_{env}"}
    _sync(server, {"a": "1"}, rule=rule, env="staging")
    _sync(server, {"a": "2"}, rule=rule, env="release/1.0")
    assert server.rows("config_staging") == {"a": "1"}
    assert server.rows("config_release_1_0") == {"a": "2"}


def test_a_template_that_is_not_a_table_name_is_refused_and_nothing_is_made(server):
    sink = server.sink({"destination_template": "x; DROP TABLE y; --{env}"})
    try:
        with pytest.raises(SqlSyncError, match="not a table name"):
            _write(sink, {"a": "1"})
    finally:
        sink.close()


def test_a_table_that_is_not_varTracks_is_refused_and_left_alone(server):
    server.query("CREATE TABLE vartrack_config (id int PRIMARY KEY, name text)")
    server.query("INSERT INTO vartrack_config VALUES (1, 'mine')")
    with pytest.raises(SqlSyncError, match="not a varTrack table: it has no _vt_id column"):
        _sync(server, CONFIG)
    assert server.query("SELECT id, name FROM vartrack_config") == [(1, "mine")]


def test_a_key_that_left_git_is_deleted_with_the_next_commit_and_only_it(server):
    _sync(server, CONFIG)
    sink = server.sink()
    try:
        assert sink.delete_keys(["cache.ttl", "never.there"], datasource="sql-config", env=ENV) == 1
        assert server.count() == 3                    # kept for commit, nothing deleted yet
        assert sink.commit(ENV) is not None
    finally:
        sink.close()
    assert set(server.rows()) == {"database.host", "database.port"}


def test_one_environment_is_one_transaction(server):
    """A second file that fails to write leaves the first one's rows unwritten: nothing was committed."""
    sink = server.sink()
    try:
        _write(sink, {"a": "1"}, file_path="one.yaml", commit_it=False)
        server.query("SELECT 1")                      # the table exists, and holds nothing yet
        assert server.count() == 0
        with pytest.raises(SqlSyncError):
            _write(sink, {"migrations": {"0001": {"sql": "SELECT 1"}}}, file_path="two.yaml", commit_it=False)
    finally:
        sink.close()                                   # no commit() ever ran
    assert server.count() == 0


def test_a_commit_that_fails_in_the_middle_writes_nothing(server):
    _sync(server, {"a": "1"})
    sink = server.sink()
    try:
        _write(sink, {"a": "2", "b": "3"}, commit="b" * 40, commit_it=False)
        # b's row is staged first alphabetically by id: make the second statement fail with an overlong key
        sink._staged[ENV].rows["z" * 64] = ("z" * 64, "acme", "d", ENV, "k" * 600, "v", None, None, None, "f", "m",
                                           "r", "b", "c")
        with pytest.raises(Exception):
            sink.commit(ENV)
    finally:
        sink.close()
    assert server.rows() == {"a": "1"}


def test_two_syncs_of_one_environment_wait_for_each_other(server):
    _sync(server, {"a": "1"})
    first, second = server.sink(), server.sink()
    order: list[str] = []
    try:
        _write(first, {"a": "2"}, commit_it=False)
        _write(second, {"a": "3"}, commit="b" * 40, commit_it=False)
        # first takes the lock and holds it by running its commit inside a long transaction of the test's own
        locked = threading.Event()
        release = threading.Event()

        def hold():
            sink = server.sink()
            try:
                with sink._transaction(sink._open(), "vartrack_config", ENV):
                    locked.set()
                    release.wait(5)
            finally:
                sink.close()

        thread = threading.Thread(target=hold)
        thread.start()
        assert locked.wait(5)

        def second_commit():
            second.commit(ENV)
            order.append("second")

        waiter = threading.Thread(target=second_commit)
        waiter.start()
        time.sleep(0.5)
        assert order == []                             # still waiting for the environment's lock
        release.set()
        thread.join(5)
        waiter.join(5)
        assert order == ["second"]
    finally:
        first.close()
        second.close()
    assert server.rows() == {"a": "3"}


def test_a_file_holding_migrations_is_refused_by_a_value_datasource(server):
    data = {"migrations": {"0001_init": {"sql": "CREATE TABLE t (id int)"}}}
    with pytest.raises(SqlSyncError, match='needs update_strategy: "STRATEGY_SCHEMA"'):
        _sync(server, data)
    assert server.query("SELECT count(*) FROM information_schema.tables WHERE table_name = 't'")[0][0] == 0


def test_read_values_is_what_the_table_holds_and_empty_before_it_exists(server):
    sink = server.sink()
    try:
        assert sink.read_values(["a.b"], "sql-config", ENV) == {}
    finally:
        sink.close()
    _sync(server, {"a": {"b": "1"}})
    sink = server.sink()
    try:
        assert sink.read_values(["a.b", "missing"], "sql-config", ENV) == {"a.b": "1"}
    finally:
        sink.close()


def test_a_read_that_fails_writes_everything_and_says_so(server, monkeypatch):
    _sync(server, CONFIG)
    sink = server.sink()
    monkeypatch.setattr(SqlSink, "_read_keys", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    try:
        out = _write(sink, CONFIG, commit="b" * 40)
    finally:
        sink.close()
    assert out["written"] == 3 and "could not read" in out["note"]


# ── STRATEGY_FILE ────────────────────────────────────────────────────────────

YAML = "database:\n  host: db.internal   # the primary\n  port: 5432\ncache:\n  ttl: 300\n"


def _file(server: Server, data=None, text: str = YAML, **more):
    import yaml as yamllib
    return _sync(server, data if data is not None else yamllib.safe_load(text),
                 update_strategy="STRATEGY_FILE", source_text=text, **more)


def test_a_file_is_one_row_with_its_shape_and_its_own_text(server):
    out = _file(server)
    assert out["strategy"] == "STRATEGY_FILE" and out["written"] == 3
    (data, content, fmt, key) = server.query(
        f"SELECT {server.q('data')}, {server.q('content')}, {server.q('format')}, {server.q('key')} "
        f"FROM {server.q('vartrack_config')}")[0]
    assert (json.loads(data) if isinstance(data, str) else data) == {
        "database": {"host": "db.internal", "port": 5432}, "cache": {"ttl": 300}}
    assert content == YAML                              # byte for byte, comment and all
    assert fmt == "yaml" and key is None
    assert server.count() == 1


def test_a_file_that_did_not_change_is_not_written_again(server):
    _file(server)
    before = server.query(f"SELECT {server.q('_vt_commit')}, {server.q('_vt_updated_at')} "
                          f"FROM {server.q('vartrack_config')}")
    out = _file(server, commit="b" * 40)
    assert (out["written"], out["unchanged"], out["commit"]) == (0, 3, None)
    assert server.query(f"SELECT {server.q('_vt_commit')}, {server.q('_vt_updated_at')} "
                        f"FROM {server.q('vartrack_config')}") == before


def test_a_file_that_changed_is_written_and_a_comment_alone_is_a_change(server):
    _file(server)
    out = _file(server, text=YAML.replace("the primary", "the primary db"), commit="b" * 40)
    assert out["written"] == 3
    assert "the primary db" in server.query(f"SELECT {server.q('content')} FROM {server.q('vartrack_config')}")[0][0]


def test_file_format_writes_the_file_in_another_format(server):
    _file(server, rule={"file_format": "json"})
    content, fmt = server.query(f"SELECT {server.q('content')}, {server.q('format')} "
                                f"FROM {server.q('vartrack_config')}")[0]
    assert fmt == "json" and json.loads(content)["database"]["host"] == "db.internal"


def test_a_datasource_changing_shape_replaces_the_other_shapes_rows_in_one_step(server):
    _sync(server, {"database": {"host": "db.internal", "port": 5432}, "cache": {"ttl": 300}},
          source_text=YAML)
    assert server.count() == 3
    out = _file(server, commit="b" * 40)
    assert out["replaced"] == 3 and server.count() == 1
    out = _sync(server, {"database": {"host": "db.internal", "port": 5432}, "cache": {"ttl": 300}}, commit="c" * 40)
    assert out["replaced"] == 1 and server.count() == 3


def test_a_file_let_go_is_deleted_by_its_path(server):
    _file(server)
    sink = server.sink(update_strategy="STRATEGY_FILE")
    try:
        assert sink.delete_file_data("sql-config", ENV, FILE) == 1
        assert sink.commit(ENV) is not None
    finally:
        sink.close()
    assert server.count() == 0


def test_read_values_of_a_file_is_its_flattened_data(server):
    _file(server)
    sink = server.sink(update_strategy="STRATEGY_FILE")
    try:
        assert sink.read_values(["database.host", "cache.ttl", "nope"], "sql-config", ENV) == {
            "database.host": "db.internal", "cache.ttl": "300"}
    finally:
        sink.close()


# ── Telling the application ──────────────────────────────────────────────────

def _listener(server: Server, channel: str):
    import psycopg
    conn = psycopg.connect(dbname=server.name, autocommit=True, **server.login)
    conn.execute(f"LISTEN {channel}")
    return conn


def test_a_change_notifies_the_channel_once_and_says_no_key_or_value(server):
    if server.engine != "postgres":
        pytest.skip("pg_notify is Postgres's")
    listener = _listener(server, "config_changed")
    try:
        _sync(server, CONFIG, notify_channel="config_changed")
        got = list(listener.notifies(timeout=2, stop_after=1))
        assert len(got) == 1
        payload = json.loads(got[0].payload)
        assert payload["env"] == ENV and payload["written"] == 3
        assert "db.internal" not in got[0].payload and "database.host" not in got[0].payload
    finally:
        listener.close()


def test_a_sync_that_changed_nothing_sends_nothing(server):
    if server.engine != "postgres":
        pytest.skip("pg_notify is Postgres's")
    _sync(server, CONFIG, notify_channel="config_changed")
    listener = _listener(server, "config_changed")
    try:
        _sync(server, CONFIG, notify_channel="config_changed", commit="b" * 40)
        assert list(listener.notifies(timeout=1, stop_after=1)) == []
    finally:
        listener.close()


def test_a_rolled_back_sync_is_never_announced(server):
    if server.engine != "postgres":
        pytest.skip("pg_notify is Postgres's")
    _sync(server, {"a": "1"}, notify_channel="config_changed")
    listener = _listener(server, "config_changed")
    sink = server.sink(notify_channel="config_changed")
    try:
        _write(sink, {"a": "2"}, commit="b" * 40, commit_it=False)
        sink._staged[ENV].rows["z" * 64] = ("z" * 64, "acme", "d", ENV, "k" * 600, "v", None, None, None, "f", "m",
                                           "r", "b", "c")
        with pytest.raises(Exception):
            sink.commit(ENV)
        assert list(listener.notifies(timeout=1, stop_after=1)) == []
    finally:
        sink.close()
        listener.close()


def test_the_drift_note_says_when_varTrack_last_wrote_the_row(server):
    sink = server.sink()
    try:
        assert sink.drift_note(ENV) == ""                       # nothing written yet
    finally:
        sink.close()
    _sync(server, {"a": "1"})
    sink = server.sink()
    try:
        note = sink.drift_note(ENV)
    finally:
        sink.close()
    assert note.startswith("changed outside varTrack after varTrack last wrote it at 20")
    assert note.endswith(" UTC")

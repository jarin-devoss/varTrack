"""
The SQL sink that stores config values (a row for each key, or for each file), against a driver that records what it is
asked: the statements of both engines, what is a parameter and what is built into the text, and what a sync keeps for
commit. tests/integration/test_sql_sink_databases.py runs the same against Postgres and MySQL.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Callable

import pytest

from app.pipeline import datasource_settings, transformer
from app.pipeline.sinks import create_sink, sink_class
from app.pipeline.sinks.key_formatter import KeyFormat
from app.pipeline.sinks.settings import Settings
from app.pipeline.sinks.sql import DEFAULT_TABLE, SqlSink, _is_schema_file, row_id, table_of
from app.pipeline.sinks.sql_schema import SqlBusy, SqlSchemaSink, SqlSyncError, _MySql, _Postgres
from app.utils.enums.sync_mode import SyncMode

ENGINES = ["postgres", "mysql"]
ENV = "production"
FILE = "config/production.yaml"


class Recorder:
    """What a driver was asked, and what a test says each statement answers."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple]] = []
        self.answers: list[tuple[str, Callable[[str, tuple], Any]]] = []
        self.transactions: list[str] = []
        self.rowcount = 1

    def answer(self, part: str, rows: Any) -> None:
        self.answers.insert(0, (part, rows if callable(rows) else (lambda *_: rows)))      # the latest says

    def run(self, sql: str, args: tuple) -> list:
        self.statements.append((sql, tuple(args or ())))
        for part, rows in self.answers:
            if part in sql:
                return rows(sql, tuple(args or ()))
        return []

    def with_(self, part: str) -> list[tuple[str, tuple]]:
        return [s for s in self.statements if part in s[0]]


class FakeCursor:
    def __init__(self, recorder: Recorder) -> None:
        self.recorder, self.description, self._rows, self.rowcount = recorder, None, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, args=None):
        self._rows = self.recorder.run(sql, args)
        self.description = [("c",)] if self._rows else None
        self.rowcount = self.recorder.rowcount

    def fetchall(self):
        return self._rows


class FakeConnection:
    broken = closed = False

    def __init__(self, recorder: Recorder) -> None:
        self.recorder = recorder

    def cursor(self):
        return FakeCursor(self.recorder)

    @contextmanager
    def transaction(self):
        self.recorder.transactions.append("begin")
        try:
            yield
        except BaseException:
            self.recorder.transactions.append("rollback")
            raise
        self.recorder.transactions.append("commit")

    def begin(self):
        self.recorder.transactions.append("begin")

    def commit(self):
        self.recorder.transactions.append("commit")

    def rollback(self):
        self.recorder.transactions.append("rollback")

    def select_db(self, _name):
        pass

    def close(self):
        pass


@pytest.fixture
def driver(monkeypatch) -> Recorder:
    recorder = Recorder()

    def opened(self):
        self.conn = FakeConnection(recorder)
        if self.name == "postgres":
            self.schema = "public"
        return self.conn

    monkeypatch.setattr(_Postgres, "open", opened)
    monkeypatch.setattr(_MySql, "open", opened)
    # The table is there, and is varTrack's own, unless a test says otherwise.
    recorder.answer("FROM pg_tables", [(1,)])
    recorder.answer("information_schema.tables", [(1,)])
    recorder.answer("information_schema.columns", [("_vt_id",), ("key",)])
    recorder.answer("GET_LOCK", [(1,)])
    return recorder


def _settings(engine: str = "postgres", **more) -> Settings:
    return Settings.of("sql", "sql-config", **{"engine": engine, "host": "db.internal", "port": 5432,
                                                "database": "app", "username": "u", "password": "pw", **more})


def _sink(engine: str = "postgres", rule: dict | None = None, **more) -> SqlSink:
    return SqlSink(settings=_settings(engine, **more), tenant_id="acme", rule_config={"datasource": "sql-config", **(rule or {})})


def _write(sink: SqlSink, data: dict, *, mode=SyncMode.GIT_SMART_REPAIR, env: str = ENV, file_path: str = FILE,
           source_text: str = "", commit: str = "a" * 40) -> dict:
    return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=mode, datasource="sql-config", env=env,
                      repo="acme/shop", branch="main", commit_sha=commit, file_path=file_path, tenant_id="acme",
                      source_text=source_text)


# ── The identity of a row ────────────────────────────────────────────────────

def test_a_rows_id_is_the_sha256_of_its_parts_and_no_two_splits_of_the_text_agree():
    assert len(row_id("acme", "sql-config", ENV, "key", "a.b")) == 64
    assert row_id("ab", "c") != row_id("a", "bc")
    assert row_id("a", "key", "x") != row_id("a", "file", "x")
    assert row_id("acme", "d", ENV, "key", "k") == row_id("acme", "d", ENV, "key", "k")


@pytest.mark.parametrize("rule,env,says", [
    ({}, "production", DEFAULT_TABLE),
    ({"destination_template": "config_{env}"}, "production", "config_production"),
    ({"destination_template": "config_{env}"}, "release/1.0", "config_release_1_0"),
    ({"destination_template": "{tenant}_{env}"}, "pr-42", "acme_pr_42"),
])
def test_the_table_is_the_datasources_or_the_templates_with_the_environment_made_safe(rule, env, says):
    assert table_of(_settings(), rule, "acme", env) == says


def test_a_datasources_own_table_is_used_when_the_rule_names_none():
    assert table_of(_settings(table="app_config"), {}, "acme", ENV) == "app_config"


@pytest.mark.parametrize("template", ["x; DROP TABLE y; --{env}", "{env}" + "x" * 70, "1{env}", "{nope}", "{env.__class__}"])
def test_a_template_that_is_not_a_table_name_is_refused(template):
    with pytest.raises(ValueError):
        table_of(_settings(), {"destination_template": template}, "acme", ENV)


# ── What a rule says without a connection ────────────────────────────────────

def _bundle(monkeypatch, **fields):
    monkeypatch.setattr(datasource_settings, "_bundle", lambda: {"datasources": {"sql-config": {"sql": {
        "engine": "postgres", "host": "h", "database": "d", **fields}}}}, raising=False)


@pytest.mark.parametrize("strategy,keys,files", [
    ("", True, False), ("STRATEGY_KEY_VALUE", True, False), ("STRATEGY_FILE", False, True),
])
def test_a_rule_prunes_keys_or_files_by_its_strategy(strategy, keys, files):
    rule = {"update_strategy": strategy} if strategy else {}
    assert SqlSink.prunes_keys(_settings(), rule) is keys
    assert SqlSink.prunes_files(_settings(), rule) is files
    assert SqlSink.compares_first(_settings(), rule) is True


def test_a_rules_key_space_is_tenant_datasource_and_environment():
    assert SqlSink.key_space(_settings(), {"datasource": "sql-config"}, "acme", "staging") == "acme/sql-config/sql-config/staging"


def test_two_datasources_on_one_table_are_one_store_and_a_template_is_another():
    one = SqlSink.store(_settings(), {})
    assert one == SqlSink.store(_settings(host="DB.internal"), {})
    assert one != SqlSink.store(_settings(), {"destination_template": "config_{env}"})
    assert one != SqlSink.store(_settings(table="other"), {})


def test_the_sink_is_chosen_by_the_strategy(monkeypatch):
    import app.pipeline.sinks as sinks
    assert sink_class("sql-config") is SqlSink
    monkeypatch.setattr("app.pipeline.sinks.settings.for_rule", lambda rule, datasource: _settings())
    assert isinstance(sinks.create_sink(datasource="sql-config",
                                        rule_config={"datasource": "sql-config", "update_strategy": "STRATEGY_SCHEMA"},
                                        tenant_id="acme"), SqlSchemaSink)
    assert isinstance(sinks.create_sink(datasource="sql-config", rule_config={"datasource": "sql-config"},
                                        tenant_id="acme"), SqlSink)


# ── What the sink refuses to be built with ───────────────────────────────────

@pytest.mark.parametrize("more,says", [
    ({"engine": "oracle"}, "engine must be postgres or mysql"),
    ({"update_strategy": "STRATEGY_DOCUMENT"}, "STRATEGY_KEY_VALUE or STRATEGY_FILE"),
    ({"update_strategy": "STRATEGY_SCHEMA"}, "STRATEGY_KEY_VALUE or STRATEGY_FILE"),
    ({"table": "x; DROP TABLE y"}, "table must be a plain table name"),
    ({"engine": "mysql", "notify_channel": "changes"}, "Postgres only"),
    ({"notify_channel": "bad name"}, "Postgres only"),
])
def test_a_datasource_this_sink_cannot_serve_is_refused(more, says):
    engine = more.pop("engine", "postgres")
    rule = {k: more.pop(k) for k in ("update_strategy",) if k in more}      # how it stores is the rule's to say
    with pytest.raises(ValueError, match=says):
        _sink(engine, rule=rule, **more)


@pytest.mark.parametrize("fmt", ["slash", "slash_dot"])
def test_a_key_format_a_database_has_no_use_for_is_refused(fmt):
    with pytest.raises(ValueError, match="does not support key format"):
        _sink(rule={"key_format": fmt})


def test_a_file_of_migrations_is_recognised_and_a_config_is_not():
    assert _is_schema_file({"migrations": {"0001": {"sql": "SELECT 1"}}})
    assert not _is_schema_file({"migrations": {"sql": "x"}})
    assert not _is_schema_file({"migrations": {}})
    assert not _is_schema_file({"database": {"host": "h"}})
    assert not _is_schema_file(None)


@pytest.mark.parametrize("engine", ENGINES)
def test_a_file_of_migrations_is_refused_before_the_database_is_asked_anything(driver, engine):
    sink = _sink(engine)
    with pytest.raises(SqlSyncError, match='needs update_strategy: "STRATEGY_SCHEMA"'):
        _write(sink, {"migrations": {"0001": {"sql": "CREATE TABLE t (id int)"}}})
    assert driver.statements == []


# ── Writing: kept for commit, written in one transaction ─────────────────────

@pytest.mark.parametrize("engine", ENGINES)
def test_a_write_runs_nothing_but_reads_until_commit(driver, engine):
    sink = _sink(engine)
    out = _write(sink, {"a": {"b": "1", "c": "2"}})
    assert out == {"written": 2, "unchanged": 0, "replaced": 0, "strategy": "STRATEGY_KEY_VALUE"}
    assert not [s for s, _ in driver.statements if s.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE"))]
    assert driver.transactions == []


@pytest.mark.parametrize("engine", ENGINES)
def test_commit_writes_every_row_in_id_order_in_one_transaction(driver, engine):
    sink = _sink(engine)
    _write(sink, {"a": "1", "b": "2", "c": "3"})
    assert sink.commit(ENV) == "a" * 12
    (insert, args), = driver.with_("INSERT INTO")
    assert driver.transactions == ["begin", "commit"]
    ids = [args[i] for i in range(0, len(args), 14)]
    assert ids == sorted(ids) and len(ids) == 3
    assert ids == sorted(row_id("acme", "sql-config", ENV, "key", k) for k in "abc")


@pytest.mark.parametrize("engine,part", [("postgres", "ON CONFLICT"), ("mysql", "ON DUPLICATE KEY UPDATE")])
def test_the_statement_is_each_engines_own_upsert(driver, engine, part):
    sink = _sink(engine)
    _write(sink, {"a": "1"})
    sink.commit(ENV)
    (insert, _), = driver.with_("INSERT INTO")
    assert part in insert
    if engine == "postgres":
        assert 'IS DISTINCT FROM EXCLUDED."value"' in insert and '%s::jsonb' in insert
        assert 'INSERT INTO "public"."vartrack_config" AS t' in insert
    else:
        assert "VALUES(`value`)" in insert and "`app`.`vartrack_config`" in insert


def test_an_explicit_upsert_all_drops_the_guard_that_skips_an_equal_row(driver):
    sink = _sink()
    _write(sink, {"a": "1"}, mode=SyncMode.GIT_UPSERT_ALL)
    sink.commit(ENV)
    assert "IS DISTINCT FROM" not in driver.with_("INSERT INTO")[0][0]


@pytest.mark.parametrize("engine", ENGINES)
def test_a_value_is_a_parameter_and_never_part_of_the_statement(driver, engine):
    nasty = "'; DROP TABLE x; --"
    sink = _sink(engine)
    _write(sink, {"note": nasty})
    sink.commit(ENV)
    assert not [s for s, _ in driver.statements if "DROP TABLE" in s]
    assert nasty in driver.with_("INSERT INTO")[0][1]


@pytest.mark.parametrize("engine", ENGINES)
def test_a_thousand_rows_to_a_statement(driver, engine):
    sink = _sink(engine)
    _write(sink, {f"k{i:04}": str(i) for i in range(2500)})
    sink.commit(ENV)
    assert [len(a) // 14 for _, a in driver.with_("INSERT INTO")] == [1000, 1000, 500]


@pytest.mark.parametrize("engine", ENGINES)
def test_a_row_the_table_holds_is_not_staged_and_a_sync_with_nothing_to_write_commits_nothing(driver, engine):
    sink = _sink(engine)
    held = {"a": "1", "b": "2"}
    driver.answer("IN (", lambda sql, args: [(row_id("acme", "sql-config", ENV, "key", k), v)
                                            for k, v in held.items() if row_id("acme", "sql-config", ENV, "key", k) in args])
    out = _write(sink, held)
    assert (out["written"], out["unchanged"]) == (0, 2)
    assert sink.commit(ENV) is None
    assert not driver.with_("INSERT INTO") and driver.transactions == []


@pytest.mark.parametrize("engine", ENGINES)
def test_only_the_differing_keys_are_written(driver, engine):
    sink = _sink(engine)
    driver.answer("IN (", lambda sql, args: [(row_id("acme", "sql-config", ENV, "key", "a"), "1"),
                                            (row_id("acme", "sql-config", ENV, "key", "b"), "old")])
    out = _write(sink, {"a": "1", "b": "2", "c": "3"})
    assert (out["written"], out["unchanged"]) == (2, 1)
    sink.commit(ENV)
    assert len(driver.with_("INSERT INTO")[0][1]) // 14 == 2


def test_a_read_that_fails_writes_everything_and_says_why(driver):
    sink = _sink()

    def broken(sql, args):
        raise RuntimeError("connection reset")

    driver.answer("IN (", broken)
    out = _write(sink, {"a": "1", "b": "2"})
    assert out["written"] == 2 and "could not read the store" in out["note"] and out["sync_mode"] == "GIT_UPSERT_ALL"


@pytest.mark.parametrize("engine", ENGINES)
def test_stale_keys_are_deleted_by_id_in_the_same_transaction(driver, engine):
    sink = _sink(engine)
    driver.answer("IN (", lambda sql, args: [(a,) for a in args])      # the table holds them all
    assert sink.delete_keys(["old.one", "old.two"], datasource="sql-config", env=ENV) == 2
    assert not driver.with_("DELETE")                  # kept for commit
    sink.commit(ENV)
    (delete, args), = driver.with_("DELETE FROM")
    assert sorted(args) == sorted(row_id("acme", "sql-config", ENV, "key", k) for k in ("old.one", "old.two"))
    assert driver.transactions == ["begin", "commit"]


def test_a_key_given_flat_is_stored_flat(driver):
    sink = _sink(rule={"key_format": "flat"})
    _write(sink, {"database": {"host": "h"}})
    sink.commit(ENV)
    (_, args), = driver.with_("INSERT INTO")
    assert row_id("acme", "sql-config", ENV, "key", "database_host") in args and "database_host" in args
    assert "database.host" not in args


# ── The environment's lock ───────────────────────────────────────────────────

def test_postgres_takes_an_advisory_lock_that_ends_with_the_transaction(driver):
    sink = _sink()
    _write(sink, {"a": "1"})
    sink.commit(ENV)
    order = [s for s, _ in driver.statements if "pg_advisory_xact_lock" in s or "INSERT INTO" in s]
    assert "pg_advisory_xact_lock" in order[0] and "INSERT INTO" in order[1]
    assert not driver.with_("pg_advisory_lock(")


def test_mysql_takes_and_frees_a_named_lock_and_a_lock_that_is_held_is_busy(driver):
    sink = _sink("mysql")
    _write(sink, {"a": "1"})
    sink.commit(ENV)
    names = [a[0] for s, a in driver.statements if "GET_LOCK" in s]
    assert len(names) == 1 and len(names[0]) <= 64 and names == [a[0] for s, a in driver.with_("RELEASE_LOCK")]
    driver.answer("GET_LOCK", [(0,)])
    sink = _sink("mysql")
    _write(sink, {"a": "2"})
    with pytest.raises(SqlBusy):
        sink.commit(ENV)


def test_a_failed_statement_rolls_the_transaction_back_and_is_raised_as_a_class_the_sync_understands(driver):
    sink = _sink("mysql")
    _write(sink, {"a": "1"})

    def broken(sql, args):
        raise type("DataError", (Exception,), {"__module__": "pymysql.err"})(1406, "Data too long for column 'a'")

    driver.answer("INSERT INTO", broken)
    with pytest.raises(SqlSyncError, match="Data too long for column 'a'"):
        sink.commit(ENV)
    assert driver.transactions == ["begin", "rollback"]
    assert driver.with_("RELEASE_LOCK")                # the lock is freed


# ── The table ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", ENGINES)
def test_a_missing_table_is_made_with_if_not_exists_and_its_columns(driver, engine):
    driver.answers = [a for a in driver.answers if a[0] not in ("FROM pg_tables", "information_schema.tables")]
    driver.answer("FROM pg_tables", [])
    driver.answer("information_schema.tables", [])
    sink = _sink(engine)
    _write(sink, {"a": "1"})
    made = [s for s, _ in driver.statements if s.startswith("CREATE TABLE IF NOT EXISTS")]
    assert len(made) == 1
    for column in ("_vt_id", "_vt_tenant", "_vt_datasource", "_vt_env", "key", "value", "data", "content", "format",
                   "_vt_managed_by", "_vt_repo", "_vt_branch", "_vt_commit", "_vt_file", "_vt_updated_at"):
        assert column in made[0]
    assert "PRIMARY KEY" in made[0] and ("jsonb" if engine == "postgres" else "json") in made[0]


def test_a_table_without_vt_id_is_refused_not_altered(driver):
    driver.answers = [a for a in driver.answers if a[0] != "information_schema.columns"]
    driver.answer("information_schema.columns", [("id",), ("name",)])
    with pytest.raises(SqlSyncError, match="table vartrack_config is not a varTrack table: it has no _vt_id column"):
        _write(_sink(), {"a": "1"})
    assert not [s for s, _ in driver.statements if s.startswith(("ALTER", "CREATE", "DROP"))]


def test_a_user_who_may_not_create_the_table_is_told_the_statement_to_run(driver):
    class Denied(Exception):
        sqlstate = "42501"

    driver.answers = [a for a in driver.answers if a[0] not in ("FROM pg_tables", "information_schema.tables")]
    driver.answer("FROM pg_tables", [])

    def denied(sql, args):
        raise Denied("permission denied for schema public")

    driver.answer("CREATE TABLE", denied)
    with pytest.raises(SqlSyncError, match="may not create table vartrack_config: ask for CREATE, or run: CREATE TABLE"):
        _write(_sink(), {"a": "1"})


def test_the_table_name_is_the_only_thing_built_into_a_statement(driver):
    sink = _sink(rule={"destination_template": "config_{env}"})
    _write(sink, {"password": "hunter2", "db": {"host": "h"}}, env="staging")
    sink.commit("staging")
    for sql, args in driver.statements:
        assert "hunter2" not in sql and "db.host" not in sql and "staging" not in sql.replace("config_staging", "")
    assert driver.with_('"public"."config_staging"')


# ── Reading, and what the file strategy keeps ────────────────────────────────

@pytest.mark.parametrize("engine", ENGINES)
def test_read_values_asks_for_the_ids_of_the_keys(driver, engine):
    sink = _sink(engine)
    driver.answer("IN (", lambda sql, args: [(row_id("acme", "sql-config", ENV, "key", "a.b"), "1")])
    assert sink.read_values(["a.b", "c.d"], "sql-config", ENV) == {"a.b": "1"}
    assert sorted(driver.with_("IN (")[0][1]) == sorted(row_id("acme", "sql-config", ENV, "key", k) for k in ("a.b", "c.d"))


def test_read_values_before_the_table_exists_is_empty(driver):
    driver.answers = [a for a in driver.answers if a[0] not in ("FROM pg_tables", "information_schema.tables")]
    driver.answer("FROM pg_tables", [])
    assert _sink().read_values(["a"], "sql-config", ENV) == {}


def test_a_failed_read_is_empty_unless_the_reader_wants_to_know(driver):
    def broken(sql, args):
        raise RuntimeError("boom")

    driver.answer("IN (", broken)
    sink = _sink()
    assert sink.read_values(["a"], "sql-config", ENV) == {}
    sink.strict_reads = True
    with pytest.raises(RuntimeError):
        sink.read_values(["a"], "sql-config", ENV)


def test_a_file_is_one_row_holding_its_shape_its_text_and_its_format(driver):
    sink = _sink(rule={"update_strategy": "STRATEGY_FILE"})
    text = "a:\n  b: 1  # kept\n"
    out = _write(sink, {"a": {"b": 1}}, source_text=text)
    assert out["strategy"] == "STRATEGY_FILE" and out["written"] == 1
    sink.commit(ENV)
    (_, args), = driver.with_("INSERT INTO")
    row = dict(zip(("id", "tenant", "datasource", "env", "key", "value", "data", "content", "format", "file"), args))
    assert row["id"] == row_id("acme", "sql-config", ENV, "file", FILE)
    assert row["key"] is None and row["value"] is None
    assert json.loads(row["data"]) == {"a": {"b": 1}} and row["content"] == text and row["format"] == "yaml"


def test_a_file_the_table_holds_unchanged_is_not_staged(driver):
    sink = _sink(rule={"update_strategy": "STRATEGY_FILE"})
    text = "a:\n  b: 1\n"
    driver.answer("WHERE \"_vt_id\" = %s", [(json.dumps({"a": {"b": 1}}), text, "yaml")])
    out = _write(sink, {"a": {"b": 1}}, source_text=text)
    assert (out["written"], out["unchanged"]) == (0, 1)
    assert sink.commit(ENV) is None


def test_a_file_that_changes_shape_takes_the_other_shapes_rows_with_it(driver):
    sink = _sink(rule={"update_strategy": "STRATEGY_FILE"})
    driver.answer("IS NOT NULL", [("old-1",), ("old-2",)])
    out = _write(sink, {"a": "1"}, source_text="a: 1\n")
    assert out["replaced"] == 2
    sink.commit(ENV)
    assert sorted(driver.with_("DELETE FROM")[0][1]) == ["old-1", "old-2"]


def test_a_file_let_go_is_deleted_by_the_ids_of_its_rows(driver):
    sink = _sink(rule={"update_strategy": "STRATEGY_FILE"})
    driver.answer("_vt_file", [("f-1",)])
    assert sink.delete_file_data("sql-config", ENV, FILE) == 1
    sink.commit(ENV)
    assert driver.with_("DELETE FROM")[0][1] == ("f-1",)


# ── Telling the application ──────────────────────────────────────────────────

def test_a_change_sends_a_notification_in_the_same_transaction_naming_no_key_and_no_value(driver):
    sink = _sink(notify_channel="config_changed")
    _write(sink, {"database": {"host": "secret-host"}})
    sink.commit(ENV)
    (_, (channel, payload)), = driver.with_("pg_notify")
    assert channel == "config_changed"
    body = json.loads(payload)
    assert body["env"] == ENV and body["written"] == 1 and "secret-host" not in payload and "database" not in payload
    inserted = [i for i, (s, _) in enumerate(driver.statements) if "INSERT INTO" in s][0]
    notified = [i for i, (s, _) in enumerate(driver.statements) if "pg_notify" in s][0]
    assert inserted < notified and driver.transactions == ["begin", "commit"]


def test_nothing_is_sent_when_nothing_changed_or_no_channel_is_set(driver):
    sink = _sink(notify_channel="config_changed")
    driver.answer("IN (", lambda sql, args: [(row_id("acme", "sql-config", ENV, "key", "a"), "1")])
    _write(sink, {"a": "1"})
    sink.commit(ENV)
    other = _sink()
    _write(other, {"b": "2"})
    other.commit(ENV)
    assert not driver.with_("pg_notify")


def test_the_drift_note_is_empty_before_anything_was_written(driver):
    driver.answer("max(", [(None,)])
    assert _sink().drift_note(ENV) == ""

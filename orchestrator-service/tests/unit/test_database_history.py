"""
The history a database says it has (GET /ui/rules/{platform}/{name}/targets/{env}/history): the rows of a SQL history
table or of MongoDB's _vartrack_migrations, with how each came to be. The sinks' reads are run against a database
kept in memory (MongoDB) or a stand-in engine (SQL); tests/integration/test_sql_sink_databases.py runs them on real ones.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from starlette.routing import Match

from app.api.routers import ui
from app.pipeline.sinks.base import BaseSink
from app.pipeline.sinks.sql_schema import SqlSchemaSink, _when


def _match(path: str):
    for route in ui.router.routes:
        found, scope = route.matches({"type": "http", "method": "GET", "path": path})
        if found == Match.FULL:
            return route.path, scope["path_params"]
    return None


@pytest.mark.parametrize("env", ["staging", "feature/login", "release/2026/11"])
def test_the_history_route_matches_an_environment_with_slashes(env):
    route, params = _match(f"/ui/rules/gitea/sql-orders/targets/{env}/history")
    assert route.endswith("/targets/{env:path}/history") and params == {"platform": "gitea", "name": "sql-orders",
                                                                         "env": env}


# ── the route ─────────────────────────────────────────────────────────────────────────────────────────────

class _Viewer:
    def can_see_target(self, rule, record):
        return record.get("env") != "secret"


class _Sink(BaseSink):
    """A sink that keeps a history, and what asking for it did."""

    def __init__(self, found=None, fail=None):
        self.found, self.fail, self.asked, self.closed = found, fail, [], False

    def history(self, env, limit=200):
        self.asked.append((env, limit))
        if self.fail:
            raise self.fail
        return self.found

    def close(self):
        self.closed = True

    def _write(self, **kwargs):                                                  # pragma: no cover
        raise NotImplementedError


RULE = {"platform": "gitea", "datasource": "sql-pg", "update_strategy": "STRATEGY_SCHEMA"}


def _route(monkeypatch, sink, rule=None):
    rule = rule or RULE
    records = [{"datasource": "sql-pg", "env": "live"}, {"datasource": "sql-pg", "env": "secret"}]
    monkeypatch.setattr(ui, "_resolve_rule", lambda *a, **k: ("acme", rule, None, records))
    monkeypatch.setattr("app.pipeline.sinks.create_sink", lambda **k: sink)


def _call(**more):
    args = dict(request=None, platform="gitea", name="sql-pg", env="live", limit=200, tenant=None, viewer=_Viewer())
    return ui.database_history(**{**args, **more})


def test_the_route_answers_with_the_rows_the_sink_read_and_closes_the_sink(monkeypatch):
    sink = _Sink({"rows": [{"id": "0001_init", "how": "adopted"}], "total": 1, "shape": None})
    _route(monkeypatch, sink)
    found = _call(limit=5)
    assert found == {"supported": True, "rows": [{"id": "0001_init", "how": "adopted"}], "total": 1, "shape": None,
                     "error": None}
    assert sink.asked == [("live", 5)] and sink.closed


def test_a_rule_that_keeps_no_history_is_not_supported_and_the_sink_is_not_opened(monkeypatch):
    sink = _Sink()
    _route(monkeypatch, sink, rule={"platform": "gitea", "datasource": "sql-pg"})
    assert _call()["supported"] is False and sink.asked == []
    _route(monkeypatch, _Sink(found=None))
    assert _call() == {"supported": False, "rows": [], "total": 0, "shape": None, "error": None}


def test_an_environment_never_synced_or_not_visible_is_not_found(monkeypatch):
    _route(monkeypatch, _Sink({"rows": [], "total": 0, "shape": None}))
    for env in ("nowhere", "secret"):
        with pytest.raises(HTTPException) as refused:
            _call(env=env)
        assert refused.value.status_code == 404 and "has not been synced yet" in refused.value.detail


def test_a_database_that_cannot_be_read_says_so_without_its_credentials(monkeypatch):
    sink = _Sink(fail=OSError("cannot connect to database shop on db.internal"))
    _route(monkeypatch, sink)
    found = _call()
    assert found["supported"] is True and found["rows"] == []
    assert "db.internal" not in found["error"] and "shop" not in found["error"]
    assert re.fullmatch(r".* \(error [0-9a-f]{8}\)", found["error"])
    assert sink.closed


# ── SQL ───────────────────────────────────────────────────────────────────────────────────────────────────

class _Engine:
    """What _Engine.history_rows hands back, without a database."""

    def __init__(self, rows, total, shape):
        self._answer = (rows, total, shape)

    def connect(self):
        pass

    def history_rows(self, limit):
        self.limit = limit
        return self._answer


def _sql_sink(engine):
    sink = SqlSchemaSink.__new__(SqlSchemaSink)
    sink._for = lambda env: engine
    return sink


def test_the_sql_history_names_each_row_by_what_it_made_and_how_it_came_to_be():
    when = datetime(2026, 12, 20, 10, 2, 11, tzinfo=timezone.utc)
    engine = _Engine([
        ("definition:active_users", "b" * 64, "CREATE OR REPLACE VIEW x AS SELECT 1", "4f2a" * 10, when, 0,
         "db/postgres.yaml", "defined"),
        ("definition:total", "c" * 64, "CREATE OR REPLACE FUNCTION total() RETURNS int AS $$ SELECT 1 $$", "4f2a" * 10,
         when, 0, "db/postgres.yaml", "defined"),
        ("0002_add_phone", "a" * 64, "ALTER TABLE users ADD COLUMN phone text", "4f2a" * 10, when, 1240,
         "db/postgres.yaml", "ran"),
        ("0001_init", "d" * 64, "CREATE TABLE users ()", "1111" * 10, datetime(2026, 12, 1, 8, 0), 0, "db/postgres.yaml",
         "adopted"),
    ], 4, ("9999" * 10, when))
    found = _sql_sink(engine).history("live", 50)
    assert engine.limit == 50 and found["total"] == 4
    assert [(r["label"], r["kind"], r["how"]) for r in found["rows"]] == [
        ("view active_users", "definition", "defined"), ("function total", "definition", "defined"),
        ("0002_add_phone", "migration", "ran"), ("0001_init", "migration", "adopted")]
    ran = found["rows"][2]
    assert (ran["tookMs"], ran["appliedAt"], ran["file"], ran["id"]) == (1240, "2026-12-20T10:02:11Z", "db/postgres.yaml",
                                                                        "0002_add_phone")
    assert found["rows"][3]["appliedAt"] == "2026-12-01T08:00:00Z"                  # a time without a zone is UTC
    assert found["shape"] == {"commit": "9999" * 10, "appliedAt": "2026-12-20T10:02:11Z"}


def test_a_database_with_no_history_table_has_no_rows():
    found = _sql_sink(_Engine([], 0, None)).history("live")
    assert found == {"rows": [], "total": 0, "shape": None}


def test_a_time_is_said_in_utc():
    assert _when(datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)) == "2026-12-20T12:00:00Z"
    assert _when(None) == "" and _when("x") == "x"



# ── a definition changed by hand ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["active_users", "keys", "history", "compare"])
def test_the_definition_route_matches_before_the_routes_that_end_in_a_fixed_word(name):
    route, params = _match(f"/ui/rules/gitea/sql-pg/targets/live/definitions/{name}")
    assert route.endswith("/targets/{env:path}/definitions/{definition}") and params["definition"] == name
    assert params["env"] == "live"


class _Definitions(_Sink):
    def __init__(self, found=None, fail=None):
        super().__init__(found, fail)
        self.named = []

    def definition_change(self, env, name):
        self.named.append((env, name))
        if self.fail:
            raise self.fail
        return self.found


def _definition(**more):
    args = dict(request=None, platform="gitea", name="sql-pg", env="live", definition="active_users", tenant=None,
                viewer=_Viewer())
    return ui.definition_change(**{**args, **more})


def test_the_definition_route_answers_with_the_texts_and_closes_the_sink(monkeypatch):
    sink = _Definitions({"kind": "view", "state": "changed", "git": "g", "madeAs": "m", "now": "n", "truncated": False,
                         "selfHeal": False})
    _route(monkeypatch, sink)
    assert _definition()["state"] == "changed"
    assert sink.named == [("live", "active_users")] and sink.closed


def test_a_definition_varTrack_did_not_make_is_not_found_and_a_values_rule_has_none(monkeypatch):
    _route(monkeypatch, _Definitions(found=None))
    with pytest.raises(HTTPException) as refused:
        _definition(definition="users")
    assert refused.value.status_code == 404 and "made no definition named users" in refused.value.detail
    sink = _Definitions({"state": "same"})
    _route(monkeypatch, sink, rule={"platform": "gitea", "datasource": "sql-pg"})
    with pytest.raises(HTTPException) as refused:
        _definition()
    assert refused.value.status_code == 404 and sink.named == []


def test_an_environment_not_visible_is_not_found_and_an_unreadable_database_is_a_bad_gateway(monkeypatch):
    _route(monkeypatch, _Definitions({"state": "same"}))
    with pytest.raises(HTTPException) as refused:
        _definition(env="secret")
    assert refused.value.status_code == 404
    _route(monkeypatch, _Definitions(fail=OSError("down at db.internal:5432")))
    with pytest.raises(HTTPException) as down:
        _definition()
    assert down.value.status_code == 502 and "db.internal" not in down.value.detail
    assert re.search(r"\(error [0-9a-f]{8}\)$", down.value.detail)


def test_a_key_row_of_a_definition_changed_by_hand_says_so(monkeypatch):
    from app.ui import views

    class Changed(BaseSink):
        def unmanaged(self, env, keys=()):
            self.changed_definitions = {"active_users": "view"}
            return [("active_users", "view changed outside varTrack"), ("users.tmp", "table added outside varTrack")]

        def close(self):
            pass

        def _write(self, **kwargs):                                              # pragma: no cover
            raise NotImplementedError

    monkeypatch.setattr("app.pipeline.sinks.create_sink", lambda **k: Changed())
    monkeypatch.setattr("app.pipeline.sinks.sink_class", lambda name: Changed)
    seen: dict = {}
    assert views._unmanaged(RULE, "acme", "live", [], seen) == [
        ("active_users", "view changed outside varTrack"), ("users.tmp", "table added outside varTrack")]
    assert seen == {"active_users": "view"}


def test_a_rule_of_a_databases_structure_is_read_with_the_sink_of_the_structure():
    # The keys list asks this sink what was changed outside varTrack: the datasource's own sink knows nothing of that.
    from app.pipeline.sinks import MongoSchemaSink, MongoSink, SqlSchemaSink, SqlSink, rule_sink_class

    schema = {"update_strategy": "STRATEGY_SCHEMA"}
    assert rule_sink_class({**schema, "datasource": "sql-shop"}, "sql-shop") is SqlSchemaSink
    assert rule_sink_class({**schema, "datasource": "mongo"}, "mongo") is MongoSchemaSink
    assert rule_sink_class({"datasource": "sql-shop"}, "sql-shop") is SqlSink
    assert rule_sink_class({"datasource": "mongo"}, "mongo") is MongoSink
    assert rule_sink_class({"datasource": "nothing"}, "nothing") is None

"""
tests/unit/test_environment_compare.py

Two databases side by side: the diff in the drift report's words, what each sink says its database holds, and the route
that reads both.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.routing import Match

from app.api.routers import ui
from app.pipeline import environment_compare as compare


def test_an_object_in_one_database_and_not_the_other_is_said_with_both_names():
    staging = {"migration 0042_add_phone": "sha256 aaa", "index orders_tmp": "on orders: (x)"}
    production = {"migration 0041_init": "sha256 bbb", "index orders_tmp": "on orders: (x)"}
    said = [d["message"] for d in compare.differences("staging", staging, "production", production)]
    assert said == ["migration 0041_init is in production and not in staging",
                    "migration 0042_add_phone is in staging and not in production"]


def test_an_object_held_differently_says_how_in_each():
    found = compare.differences("staging", {"migration 0001": "sha256 aaa"}, "production",
                                {"migration 0001": "sha256 bbb, adopted"})
    assert found == [{"object": "migration 0001", "state": "differs",
                      "message": "migration 0001 differs: sha256 aaa in staging, sha256 bbb, adopted in production"}]


def test_migrations_come_first_then_tables_and_the_rest():
    a = {"index i": "", "column t.c": "int", "table t": "", "migration 0001": "x", "view v": "x"}
    assert [d["object"] for d in compare.differences("a", a, "b", {})] == [
        "migration 0001", "table t", "column t.c", "index i", "view v"]


def test_the_same_databases_have_no_differences():
    held = {"migration 0001": "sha256 aaa", "table users": ""}
    found = compare.report("staging", held, "production", dict(held))
    assert found["same"] is True and found["count"] == 0 and found["differences"] == []


def test_a_report_lists_two_hundred_and_counts_the_rest():
    many = {f"column t.c{i:04}": "int" for i in range(250)}
    found = compare.report("a", many, "b", {})
    assert found["count"] == 250 and len(found["differences"]) == 200 and found["objects"] == [250, 0]


# ── the route ─────────────────────────────────────────────────────────────────

def _match(method: str, path: str):
    for route in ui.router.routes:
        found, scope = route.matches({"type": "http", "method": method, "path": path})
        if found == Match.FULL:
            return route.path, scope["path_params"]
    return None


@pytest.mark.parametrize("env", ["staging", "feature/login", "release/2026/11"])
def test_the_compare_route_matches_an_environment_with_slashes(env):
    route, params = _match("GET", f"/ui/rules/gitea/sql/targets/{env}/compare")
    assert route.endswith("/targets/{env:path}/compare") and params["env"] == env


class _Viewer:
    def can_see_target(self, rule, record):
        return record.get("env") != "secret"


def _route(monkeypatch, contents, records=None, rule=None):
    rule = rule or {"platform": "gitea", "datasource": "sql"}
    records = records or [{"datasource": "sql", "env": "staging"}, {"datasource": "sql", "env": "production"},
                          {"datasource": "sql", "env": "secret"}]
    monkeypatch.setattr(ui, "_resolve_rule", lambda *a, **k: ("acme", rule, None, records))
    monkeypatch.setattr(ui, "_contents_of", lambda r, tenant, env: contents[env])


def _call(**more):
    args = dict(request=None, platform="gitea", datasource="sql", env="staging", with_target="production",
                with_rule=None, tenant=None, viewer=_Viewer())
    return ui.compare_environments(**{**args, **more})


def test_the_route_compares_two_environments_of_a_rule(monkeypatch):
    _route(monkeypatch, {"staging": {"migration 0042": "sha256 a"}, "production": {}})
    found = _call()
    assert found["same"] is False
    assert found["differences"][0]["message"] == "migration 0042 is in staging and not in production"


def test_an_environment_never_synced_or_not_visible_is_not_found(monkeypatch):
    _route(monkeypatch, {"staging": {}, "production": {}, "secret": {}})
    for other in ("nowhere", "secret"):
        with pytest.raises(HTTPException) as refused:
            _call(with_target=other)
        assert refused.value.status_code == 404 and "has not been synced yet" in refused.value.detail


def test_another_rule_is_named_as_platform_slash_datasource(monkeypatch):
    _route(monkeypatch, {"staging": {}, "production": {}})
    with pytest.raises(HTTPException) as refused:
        _call(with_rule="gitea")
    assert refused.value.status_code == 400


def test_a_sink_with_nothing_to_compare_answers_409(monkeypatch):
    from app.pipeline.sinks.base import BaseSink

    class Sink:
        contents = BaseSink.contents
        close = staticmethod(lambda: None)

    monkeypatch.setattr("app.pipeline.sinks.create_sink", lambda **k: Sink())
    with pytest.raises(HTTPException) as refused:
        ui._contents_of({"datasource": "redis"}, "acme", "staging")
    assert refused.value.status_code == 409

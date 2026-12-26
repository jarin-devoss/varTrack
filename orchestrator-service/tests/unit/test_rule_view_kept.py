"""
tests/unit/test_rule_view_kept.py

A rule's view (app/ui/views.py, rule_view) is built once for the same rule, the same records and tasks and the same
comparisons, and handed out as a copy the caller may mark.
"""
from __future__ import annotations

import pytest

from app.ui import views


def _rule(**kw):
    return {"platform": "github", "datasource": "redis", "branch_map": {"main": "production"}, "branch_as_env": True, **kw}


def _record(env="production", task="t1"):
    return {"env": env, "datasource": "redis", "repository": "acme/configs", "ref": "main", "revision": "abc", "desired": {"a": "1"},
            "secretDigests": {}, "files": ["app.yaml"], "lastSync": {"taskId": task, "state": "SUCCEEDED"}}


@pytest.fixture(autouse=True)
def built(monkeypatch):
    views._compare_cache.clear()
    calls = []

    def target_view(rule, tenant, record, *, recent_tasks):
        calls.append(record["env"])
        return {"env": record["env"], "drift": "in_sync", "lastSync": record["lastSync"]}

    monkeypatch.setattr(views, "target_view", target_view)
    monkeypatch.setattr(views, "rule_base", lambda rule, tenant: {"name": "github/redis"})
    return calls


def test_the_same_records_and_tasks_are_built_once(built):
    rule, records, tasks = _rule(), [_record()], [{"taskId": "t1", "rule": "github/redis"}]
    first = views.rule_view(rule, "acme", records, tasks)
    second = views.rule_view(rule, "acme", records, tasks)
    assert built == ["production"] and first == second


def test_what_a_caller_marks_on_a_view_is_not_on_the_next(built):
    rule, records = _rule(), [_record()]
    first = views.rule_view(rule, "acme", records, [])
    first["targets"][0]["fedBy"] = "main"
    assert "fedBy" not in views.rule_view(rule, "acme", records, [])["targets"][0]


def test_other_records_a_new_task_or_a_changed_rule_build_it_again(built):
    rule, records, tasks = _rule(), [_record()], []
    views.rule_view(rule, "acme", records, tasks)
    views.rule_view(rule, "acme", [_record(task="t2")], tasks)                                     # a new write: new records
    views.rule_view(rule, "acme", records, [{"taskId": "t9", "rule": "github/redis"}])             # a task of this rule
    views.rule_view({**rule, "branch_map": {"develop": "qa"}}, "acme", records, tasks)             # a changed rule
    assert len(built) == 4


def test_a_task_of_another_rule_does_not_build_it_again(built):
    rule, records = _rule(), [_record()]
    tasks = [{"taskId": "t1", "rule": "github/redis"}]
    views.rule_view(rule, "acme", records, tasks)
    views.rule_view(rule, "acme", records, [*tasks, {"taskId": "t2", "rule": "github/mongo"}])
    assert built.count("production") == 1


def test_a_new_comparison_builds_it_again(built):
    rule, records = _rule(), [_record()]
    views.rule_view(rule, "acme", records, [])
    views._compare_cache[("acme", "redis", "production")] = (123.0, "t1", {"checkedAt": "x"})
    views.rule_view(rule, "acme", records, [])
    assert built.count("production") == 2


def test_it_is_built_again_after_a_few_seconds(built, monkeypatch):
    rule, records = _rule(), [_record()]
    clock = {"now": 100.0}
    monkeypatch.setattr(views.time, "monotonic", lambda: clock["now"])
    views.rule_view(rule, "acme", records, [])
    clock["now"] += views.VIEW_SECONDS + 1
    views.rule_view(rule, "acme", records, [])
    assert built.count("production") == 2


def test_the_oldest_view_is_dropped_when_there_are_too_many(built, monkeypatch):
    monkeypatch.setattr(views, "VIEW_ENTRIES", 2)
    records = [_record()]
    for n in range(3):
        views.rule_view(_rule(file_name=f"f{n}.yaml"), "acme", records, [])
    assert len(views._views) == 2

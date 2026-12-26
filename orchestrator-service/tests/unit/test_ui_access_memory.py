"""
tests/unit/test_ui_access_memory.py

The engine's answers are kept per session for UI_PERMISSION_CACHE_SECONDS (app/ui/access.py), and a page of a rule's
environments asks for all of them in one call.
"""
from __future__ import annotations

import pytest

from app import authz_client
from app.ui import access

RULE = {"platform": "gitea", "datasource": "redis", "branch_map": {"main": "production", "develop": "staging"}}
OTHER = {"platform": "gitea", "datasource": "mongo", "branch_map": {"main": "production"}}


class Engine:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail_next = False

    def _maybe_fail(self) -> None:
        if self.fail_next:
            self.fail_next = False
            raise authz_client.Unavailable("the permission engine is unreachable")

    def identify(self, identity):
        self.calls.append(("identify",))
        self._maybe_fail()
        return authz_client.Who(platform=identity[0], login="alice", admin=False)

    def decide(self, identities, action, *, rule=None, envs=(), env="", source_repo="", tenant="", file_path="", via="ui"):
        self.calls.append(("decide", action, env, source_repo))
        self._maybe_fail()
        return authz_client.Decision(allowed=True, branch=f"branch-of-{env}")

    def decide_many(self, identities, rule, questions, *, envs=(), tenant="", via="ui"):
        self.calls.append(("decide_many", [q["env"] for q in questions]))
        self._maybe_fail()
        return [authz_client.Decision(allowed=True, branch=f"branch-of-{q['env']}") for q in questions]

    def readable_rules(self, identities, rules, envs=None, tenant=""):
        self.calls.append(("readable_rules", len(rules)))
        self._maybe_fail()
        return False, {i: authz_client.RuleAccess(permission="write", can_sync=True) for i in range(len(rules))}

    def forget(self, identities):
        self.calls.append(("forget",))


@pytest.fixture
def engine():
    fake = Engine()
    authz_client.set_client(fake)
    yield fake
    authz_client.set_client(None)


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(access.time, "monotonic", lambda: now["t"])
    return now


def _viewer(session_id="s1"):
    session = {"identities": {"gitea": {"accessToken": "tok", "user": {"login": "alice"}}}, "primary": "gitea"}
    return access.UserViewer(None, session_id, session)


def test_the_same_question_in_the_same_session_is_asked_once_for_fifteen_seconds(engine, clock):
    assert _viewer().decide(RULE, "dry_run", "production").branch == "branch-of-production"
    assert _viewer().decide(RULE, "dry_run", "production").branch == "branch-of-production"     # a new request, the same session
    assert engine.calls == [("decide", "dry_run", "production", "")]
    clock["t"] += 14
    _viewer().decide(RULE, "dry_run", "production")
    assert len(engine.calls) == 1
    clock["t"] += 2
    _viewer().decide(RULE, "dry_run", "production")
    assert len(engine.calls) == 2


def test_another_session_another_environment_or_another_rule_is_another_question(engine, clock):
    _viewer("s1").decide(RULE, "dry_run", "production")
    _viewer("s2").decide(RULE, "dry_run", "production")
    _viewer("s1").decide(RULE, "dry_run", "staging")
    _viewer("s1").decide(OTHER, "dry_run", "production")
    _viewer("s1").decide(RULE, "sync", "production")
    assert len(engine.calls) == 5


def test_nothing_is_kept_when_the_time_is_zero(engine, clock, monkeypatch):
    monkeypatch.setenv("UI_PERMISSION_CACHE_SECONDS", "0")
    _viewer().decide(RULE, "dry_run", "production")
    _viewer().decide(RULE, "dry_run", "production")
    assert len(engine.calls) == 2


def test_the_time_comes_from_the_environment_and_a_bad_value_is_the_default(monkeypatch):
    monkeypatch.setenv("UI_PERMISSION_CACHE_SECONDS", "40")
    assert access.remember_seconds() == 40
    monkeypatch.setenv("UI_PERMISSION_CACHE_SECONDS", "soon")
    assert access.remember_seconds() == 15
    monkeypatch.delenv("UI_PERMISSION_CACHE_SECONDS")
    assert access.remember_seconds() == 15


def test_an_answer_that_failed_is_not_kept(engine, clock):
    engine.fail_next = True
    with pytest.raises(authz_client.Unavailable):
        _viewer().decide(RULE, "dry_run", "production")
    assert _viewer().decide(RULE, "dry_run", "production").allowed
    assert len(engine.calls) == 2


def test_signing_out_drops_what_was_kept(engine, clock):
    _viewer().decide(RULE, "dry_run", "production")
    _viewer("s2").decide(RULE, "dry_run", "production")
    _viewer().forget()
    _viewer().decide(RULE, "dry_run", "production")
    _viewer("s2").decide(RULE, "dry_run", "production")
    assert [c[0] for c in engine.calls] == ["decide", "decide", "forget", "decide"]       # s2 kept its own


def test_the_functions_that_end_a_session_drop_its_answers_even_without_the_session(engine, clock):
    _viewer().decide(RULE, "dry_run", "production")
    access.forget("s1", None)
    _viewer().decide(RULE, "dry_run", "production")
    assert len(engine.calls) == 2


def test_the_admin_answer_is_kept_for_the_session(engine, clock):
    assert _viewer().is_admin is False
    assert _viewer().is_admin is False
    assert engine.calls == [("identify",)]


def test_the_rules_a_session_may_read_are_asked_once_per_set_of_rules(engine, clock):
    first = _viewer().visible_rules([RULE, OTHER], [], "acme")
    second = _viewer().visible_rules([RULE, OTHER], [], "acme")
    assert [r["datasource"] for r, _ in first] == [r["datasource"] for r, _ in second] == ["redis", "mongo"]
    assert engine.calls == [("readable_rules", 2)]
    _viewer().visible_rules([RULE], [], "acme")                                    # other rules, other question
    _viewer().visible_rules([RULE, OTHER], [{"env": "qa", "datasource": "redis"}], "acme")      # another environment written
    assert len(engine.calls) == 3


def test_the_environments_of_a_page_are_asked_in_one_call(engine, clock):
    got = _viewer().decide_many(RULE, "dry_run", ["production", "staging", "qa", "staging"], "acme")
    assert {env: d.branch for env, d in got.items()} == {"production": "branch-of-production", "staging": "branch-of-staging",
                                                         "qa": "branch-of-qa"}
    assert engine.calls == [("decide_many", ["production", "staging", "qa"])]


def test_only_the_environments_not_kept_are_asked_for_and_all_are_kept(engine, clock):
    viewer = _viewer()
    viewer.decide(RULE, "dry_run", "production", "acme")
    engine.calls.clear()
    viewer.decide_many(RULE, "dry_run", ["production", "staging"], "acme")
    assert engine.calls == [("decide_many", ["staging"])]
    engine.calls.clear()
    viewer.decide_many(RULE, "dry_run", ["production", "staging"], "acme")
    viewer.decide(RULE, "dry_run", "staging", "acme")
    assert engine.calls == []


def test_the_open_viewer_answers_many_environments_by_its_own_rule():
    got = access.Viewer().decide_many(RULE, "dry_run", ["production", "nowhere"])
    assert got["production"].allowed and got["production"].branch == "main"
    assert not got["nowhere"].allowed and got["nowhere"].denied_by == "rule"


def test_what_is_kept_is_bounded(engine, clock, monkeypatch):
    monkeypatch.setattr(access, "MAX_REMEMBERED", 10)
    for n in range(10):
        _viewer(f"s{n}").decide(RULE, "dry_run", "production")
    clock["t"] += 100                                      # all of them expired
    _viewer("late").decide(RULE, "dry_run", "production")
    assert access._remembered._size == 1
    for n in range(12):                                    # all valid: nothing grows past the bound
        _viewer(f"v{n}").decide(RULE, "dry_run", "production")
    assert access._remembered._size <= 10

"""
tests/unit/test_ui_snapshot.py

What the API holds of the ledger (app/ui/snapshot.py): read again only when a write raised a count (app/ui/ledger.py,
_bump), and answered from what is held while Redis does not answer.
"""
from __future__ import annotations

import json

import pytest

from app.ui import ledger, snapshot


class LedgerRedis:
    """Just enough Redis for the ledger: strings, sets, lists and the hash of counts, and a count of every command."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.calls: list[str] = []
        self.down = False

    def _do(self, name: str) -> None:
        self.calls.append(name)
        if self.down:
            raise ConnectionError("redis is down")

    def set(self, key, value, ex=None, nx=False):
        self._do("set")
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    def get(self, key):
        self._do("get")
        return self.kv.get(key)

    def mget(self, keys):
        self._do("mget")
        return [self.kv.get(k) for k in keys]

    def sadd(self, key, member):
        self._do("sadd")
        self.sets.setdefault(key, set()).add(member)

    def smembers(self, key):
        self._do("smembers")
        return set(self.sets.get(key, set()))

    def lpush(self, key, value):
        self._do("lpush")
        self.lists.setdefault(key, []).insert(0, value)

    def lrem(self, key, _count, value):
        self._do("lrem")
        self.lists[key] = [v for v in self.lists.get(key, []) if v != value]

    def ltrim(self, key, start, stop):
        self._do("ltrim")
        self.lists[key] = self.lists.get(key, [])[start:stop + 1]

    def lrange(self, key, start, stop):
        self._do("lrange")
        return self.lists.get(key, [])[start:stop + 1]

    def delete(self, key):
        self._do("delete")
        return 1 if self.kv.pop(key, None) is not None else 0

    def srem(self, key, member):
        self._do("srem")
        self.sets.get(key, set()).discard(member)

    def hincrby(self, key, field, amount):
        self._do("hincrby")
        held = self.hashes.setdefault(key, {})
        held[field] = str(int(held.get(field, "0")) + amount)

    def hgetall(self, key):
        self._do("hgetall")
        return dict(self.hashes.get(key, {}))

    def count(self, name: str) -> int:
        return self.calls.count(name)


@pytest.fixture
def redis(monkeypatch):
    fake = LedgerRedis()
    monkeypatch.setattr(ledger, "_redis", lambda: fake)
    return fake


def _target(env="production", datasource="mongo", task="t1"):
    ledger.record_target(tenant="acme", platform="gitea", datasource=datasource, env=env, repo_url="http://git/acme/c.git",
                         ref="main", revision="abc", file_path="a.yaml", flat_data={"a": "1"}, secret_fields=(),
                         commit_message="", author="", sync={"taskId": task})


def _task(task_id, state="SUCCEEDED", rule="gitea/mongo", new=True):
    ledger.record_task({"taskId": task_id, "state": state, "rule": rule, "createdAt": ledger.now_iso()}, tenant="acme", new=new)


# ── The counts ────────────────────────────────────────────────────────────────

def test_every_kind_of_write_raises_the_count_of_its_part(redis):
    assert ledger.generations("acme") == {"targets": 0, "tasks": 0, "events": 0}
    _target()
    assert ledger.generations("acme") == {"targets": 1, "tasks": 0, "events": 0}
    ledger.record_waiting(tenant="acme", platform="gitea", datasource="mongo", env="qa", repo_url="r", ref="main",
                          revision="a", commit_message="", author="", sync={})
    ledger.update_target_sync(tenant="acme", datasource="mongo", env="qa", sync={"taskId": "t2"})
    ledger.forget_target("acme", "mongo", "qa")
    assert ledger.generations("acme")["targets"] == 4
    _task("t1")
    assert ledger.record_task_if_absent({"taskId": "t2", "state": "PENDING"}, tenant="acme") is True
    assert ledger.record_task_if_absent({"taskId": "t2", "state": "PENDING"}, tenant="acme") is False
    assert ledger.generations("acme")["tasks"] == 2          # the one that was already there wrote nothing
    ledger.record_event(tenant="acme", reason="SyncSucceeded", message="m")
    assert ledger.generations("acme") == {"targets": 4, "tasks": 2, "events": 1}


def test_the_count_comes_after_the_write(redis):
    seen = []
    original = redis.hincrby

    def watch(key, field, amount):
        seen.append(bool(redis.kv))             # what was written is there when the count moves
        return original(key, field, amount)

    redis.hincrby = watch
    _target()
    assert seen == [True]


def test_a_count_that_cannot_be_raised_does_not_fail_the_write(redis):
    redis.hincrby = lambda *a: (_ for _ in ()).throw(ConnectionError("gone"))
    _target()
    assert ledger.get_target("acme", "mongo", "production")["env"] == "production"


# ── Targets ───────────────────────────────────────────────────────────────────

def test_a_read_with_the_same_count_reads_nothing_from_the_targets(redis):
    _target()
    assert [t["env"] for t in snapshot.list_targets("acme")] == ["production"]
    redis.calls.clear()
    for _ in range(5):
        assert [t["env"] for t in snapshot.list_targets("acme")] == ["production"]
    assert redis.count("mget") == 0 and redis.count("smembers") == 0
    assert redis.count("hgetall") == 5          # one small read per request, the count


def test_a_write_makes_the_next_read_see_it(redis):
    _target()
    snapshot.list_targets("acme")
    _target(env="staging")
    assert sorted(t["env"] for t in snapshot.list_targets("acme")) == ["production", "staging"]
    ledger.forget_target("acme", "mongo", "staging")
    assert [t["env"] for t in snapshot.list_targets("acme")] == ["production"]


def test_a_tenant_does_not_see_the_snapshot_of_another(redis):
    _target()
    snapshot.list_targets("acme")
    assert snapshot.list_targets("other") == []


def test_what_is_held_is_read_again_after_a_while_whatever_the_count_says(redis, monkeypatch):
    _target()
    clock = {"now": 1000.0}
    monkeypatch.setattr(snapshot.time, "monotonic", lambda: clock["now"])
    snapshot.list_targets("acme")                      # held at 1000
    redis.calls.clear()
    snapshot.list_targets("acme")
    assert redis.count("mget") == 0
    clock["now"] += snapshot.MAX_AGE_SECONDS + 1
    snapshot.list_targets("acme")
    assert redis.count("mget") == 1


# ── Tasks ─────────────────────────────────────────────────────────────────────

def test_a_new_task_is_listed_and_a_finished_one_is_not_read_again(redis):
    _task("t1")
    _task("t2")
    assert [t["taskId"] for t in snapshot.list_tasks("acme")] == ["t2", "t1"]
    _task("t3")
    asked = []
    original = redis.mget
    redis.mget = lambda keys: (asked.extend(keys), original(keys))[1]
    assert [t["taskId"] for t in snapshot.list_tasks("acme")] == ["t3", "t2", "t1"]
    assert asked == [ledger._key("task", "t3"), ledger._key("task", "t2")]       # the new one, and the one that was first


def test_only_the_new_and_the_unfinished_tasks_are_asked_for(redis):
    _task("t1")
    _task("t2", state="RUNNING")
    snapshot.list_tasks("acme")
    asked = []
    original = redis.mget
    redis.mget = lambda keys: (asked.extend(keys), original(keys))[1]
    _task("t2", state="SUCCEEDED", new=False)           # t2 finished: its record changed
    _task("t3")
    tasks = snapshot.list_tasks("acme")
    assert sorted(asked) == sorted([ledger._key("task", "t2"), ledger._key("task", "t3")])
    assert [(t["taskId"], t["state"]) for t in tasks] == [("t3", "SUCCEEDED"), ("t2", "SUCCEEDED"), ("t1", "SUCCEEDED")]


def test_a_task_that_started_again_under_its_id_is_listed_once_at_the_front(redis):
    _task("t1", state="FAILED")
    _task("t2")
    snapshot.list_tasks("acme")
    _task("t1", state="RETRYING")
    assert [(t["taskId"], t["state"]) for t in snapshot.list_tasks("acme")] == [("t1", "RETRYING"), ("t2", "SUCCEEDED")]


def test_tasks_are_filtered_by_rule_and_by_the_rules_a_viewer_may_read_before_the_limit(redis):
    _task("t1", rule="gitea/mongo")
    _task("t2", rule="gitea/redis")
    _task("t3", rule="gitea/mongo")
    assert [t["taskId"] for t in snapshot.list_tasks("acme", rule="gitea/mongo")] == ["t3", "t1"]
    assert [t["taskId"] for t in snapshot.list_tasks("acme", rules={"gitea/mongo"}, limit=2)] == ["t3", "t1"]
    assert snapshot.list_tasks("acme", rules=set()) == []
    assert [t["taskId"] for t in snapshot.list_tasks("acme", limit=1)] == ["t3"]


def test_a_finished_task_whose_record_expired_stays_until_it_leaves_the_list(redis):
    _task("t1")
    _task("t2")
    snapshot.list_tasks("acme")
    del redis.kv[ledger._key("task", "t1")]
    _task("t3")
    assert [t["taskId"] for t in snapshot.list_tasks("acme")] == ["t3", "t2", "t1"]       # held: a finished task is not read again


def test_an_unfinished_task_whose_record_expired_is_no_longer_listed(redis):
    _task("t1", state="RUNNING")
    snapshot.list_tasks("acme")
    del redis.kv[ledger._key("task", "t1")]
    _task("t2")
    assert [t["taskId"] for t in snapshot.list_tasks("acme")] == ["t2"]


# ── Events ────────────────────────────────────────────────────────────────────

def test_the_events_in_front_of_the_held_first_one_are_added(redis):
    for n in range(3):
        ledger.record_event(tenant="acme", reason="r", message=f"m{n}", rule="gitea/mongo")
    assert [e["message"] for e in snapshot.list_events("acme")] == ["m2", "m1", "m0"]
    ledger.record_event(tenant="acme", reason="r", message="m3", rule="gitea/redis")
    redis.calls.clear()
    shown = snapshot.list_events("acme")
    assert [e["message"] for e in shown] == ["m3", "m2", "m1", "m0"]
    assert [e["message"] for e in snapshot.list_events("acme", rule="gitea/mongo")] == ["m2", "m1", "m0"]
    assert [e["message"] for e in snapshot.list_events("acme", rules={"gitea/redis"})] == ["m3"]
    assert [e["message"] for e in snapshot.list_events("acme", limit=2)] == ["m3", "m2"]


def test_more_new_events_than_the_head_is_long_make_a_full_read(redis):
    ledger.record_event(tenant="acme", reason="r", message="first")
    snapshot.list_events("acme")
    for n in range(snapshot._EVENT_HEAD + 5):
        ledger.record_event(tenant="acme", reason="r", message=f"n{n}")
    shown = snapshot.list_events("acme", limit=500)
    assert len(shown) == snapshot._EVENT_HEAD + 6 and shown[-1]["message"] == "first" and shown[0]["message"] == f"n{snapshot._EVENT_HEAD + 4}"


# ── Redis that does not answer ────────────────────────────────────────────────

def test_while_redis_does_not_answer_what_is_held_is_given_and_since_when(redis):
    _target()
    _task("t1")
    assert snapshot.stale_since("acme") is None
    snapshot.list_targets("acme")
    snapshot.list_tasks("acme")
    redis.down = True
    assert [t["env"] for t in snapshot.list_targets("acme")] == ["production"]
    assert [t["taskId"] for t in snapshot.list_tasks("acme")] == ["t1"]
    assert snapshot.stale_since("acme") is not None
    redis.down = False
    snapshot.list_targets("acme")
    assert snapshot.stale_since("acme") is None


def test_a_process_that_holds_nothing_raises_as_the_ledger_does(redis):
    redis.down = True
    with pytest.raises(ConnectionError):
        snapshot.list_targets("acme")


def test_a_refresh_that_fails_after_the_count_moved_answers_from_what_is_held(redis, monkeypatch):
    _target()
    snapshot.list_targets("acme")
    _target(env="staging")
    monkeypatch.setattr(ledger, "list_targets", lambda tenant: (_ for _ in ()).throw(ConnectionError("gone")))
    assert [t["env"] for t in snapshot.list_targets("acme")] == ["production"]
    assert snapshot.stale_since("acme") is not None


def test_a_redis_that_has_no_counts_is_read_every_time(monkeypatch):
    class Plain:
        def hgetall(self, key):
            return None

    monkeypatch.setattr(ledger, "_redis", lambda: Plain())
    reads = []
    monkeypatch.setattr(ledger, "list_targets", lambda tenant: reads.append(1) or [{"env": "x"}])
    snapshot.list_targets("acme")
    snapshot.list_targets("acme")
    assert len(reads) == 2


def test_the_documents_written_are_the_ones_read(redis):
    _target()
    assert json.loads(redis.kv[ledger._key("target", "acme", "mongo", "production")])["revision"] == "abc"
    assert snapshot.list_targets("acme")[0]["revision"] == "abc"


# ── What the pages say ────────────────────────────────────────────────────────

def _page(route, **options):
    """The UI route function, as a request for tenant acme would call it."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.api.routers import ui

    with (patch.object(ui, "_tenants", return_value=["acme"]), patch.object(ui, "_visible_names", return_value=None)):
        return getattr(ui, route)(SimpleNamespace(), tenant=None, viewer=None, rule=None, **options)


def test_a_page_says_stale_only_while_redis_does_not_answer(redis):
    _task("t1")
    _target()
    ledger.record_event(tenant="acme", reason="SyncSucceeded", message="m")
    assert "stale" not in _page("list_tasks", limit=100)
    assert [e["message"] for e in _page("list_events", limit=100)["events"]] == ["m"]

    redis.down = True
    for page, key in (("list_tasks", "tasks"), ("list_events", "events")):
        answer = _page(page, limit=100)
        assert "stale" in answer, page
        assert answer["stale"] <= ledger.now_iso()               # since when: an ISO time

    redis.down = False
    assert "stale" not in _page("list_tasks", limit=100)
    assert "stale" not in _page("list_events", limit=100)


def test_the_tasks_a_page_shows_while_redis_is_down_are_the_last_it_read(redis):
    _task("t1")
    assert [t["taskId"] for t in _page("list_tasks", limit=100)["tasks"]] == ["t1"]
    redis.down = True
    answer = _page("list_tasks", limit=100)
    assert [t["taskId"] for t in answer["tasks"]] == ["t1"] and "stale" in answer


def test_one_target_is_read_from_the_snapshot_while_redis_is_down(redis):
    _target(env="production", datasource="mongo")
    _target(env="staging", datasource="mongo")
    assert snapshot.get_target("acme", "mongo", "staging")["env"] == "staging"
    redis.down = True
    assert snapshot.get_target("acme", "mongo", "staging")["env"] == "staging"
    assert snapshot.get_target("acme", "mongo", "qa") is None
    assert snapshot.get_target("acme", "redis", "staging") is None

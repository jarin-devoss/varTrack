"""
tests/integration/test_ui_snapshot_redis.py

What the API holds of the ledger (app/ui/snapshot.py), against a real Redis and two connections that stand for two API
processes: a write made through one is seen by the next read of the other, and what is held is answered while Redis does
not answer.

Skipped unless VARTRACK_TEST_REDIS names a throwaway Redis (the keys of the tenant "snapshot-test-*" are removed):

    docker run --rm -d -p 16379:6379 redis:7-alpine
    VARTRACK_TEST_REDIS=redis://localhost:16379/0 python -m pytest tests/integration/test_ui_snapshot_redis.py
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest

URL = os.environ.get("VARTRACK_TEST_REDIS", "")

_stand_in = sys.modules.pop("redis", None)
try:
    import redis as real_redis
except ImportError:                                           # pragma: no cover
    real_redis = None
finally:
    if _stand_in is not None:
        sys.modules["redis"] = _stand_in

pytestmark = pytest.mark.skipif(not URL or real_redis is None, reason="VARTRACK_TEST_REDIS is not set")

from app.ui import ledger, snapshot  # noqa: E402


@pytest.fixture
def processes(monkeypatch):
    """Two connections that stand for two API processes; `as_process(n)` is the one the ledger uses next."""
    clients = [real_redis.Redis.from_url(URL, decode_responses=True) for _ in range(2)]
    current = {"n": 0}
    monkeypatch.setattr(ledger, "_redis", lambda: clients[current["n"]])

    def as_process(n: int) -> None:
        current["n"] = n

    tenant = f"snapshot-test-{uuid.uuid4().hex[:8]}"
    yield tenant, as_process, clients
    for key in clients[0].scan_iter(f"vt:ui:*{tenant}*"):
        clients[0].delete(key)
    for task_key in clients[0].scan_iter("vt:ui:task:snapshot-test-*"):
        clients[0].delete(task_key)
    for c in clients:
        c.close()


def _target(tenant, env):
    ledger.record_target(tenant=tenant, platform="gitea", datasource="mongo", env=env, repo_url="http://git/acme/c.git", ref="main",
                         revision="abc", file_path="a.yaml", flat_data={"a": "1"}, secret_fields=(), commit_message="",
                         author="", sync={"taskId": "t1"})


def test_a_write_through_one_process_is_seen_by_the_next_read_of_the_other(processes):
    tenant, as_process, _ = processes
    as_process(0)
    _target(tenant, "production")
    assert [t["env"] for t in snapshot.list_targets(tenant)] == ["production"]
    as_process(1)
    assert [t["env"] for t in snapshot.list_targets(tenant)] == ["production"]
    _target(tenant, "staging")                                     # written through process 1
    as_process(0)
    assert sorted(t["env"] for t in snapshot.list_targets(tenant)) == ["production", "staging"]
    ledger.forget_target(tenant, "mongo", "staging")
    as_process(1)
    assert [t["env"] for t in snapshot.list_targets(tenant)] == ["production"]


def test_tasks_and_events_written_by_one_process_are_listed_by_the_other(processes):
    tenant, as_process, _ = processes
    ids = [f"snapshot-test-{uuid.uuid4().hex[:8]}" for _ in range(3)]
    as_process(0)
    ledger.record_task({"taskId": ids[0], "state": "RUNNING", "rule": "gitea/mongo", "createdAt": ledger.now_iso()}, tenant=tenant, new=True)
    assert [t["taskId"] for t in snapshot.list_tasks(tenant)] == [ids[0]]
    as_process(1)
    ledger.record_task({"taskId": ids[0], "state": "SUCCEEDED", "rule": "gitea/mongo", "createdAt": ledger.now_iso()}, tenant=tenant)
    ledger.record_task({"taskId": ids[1], "state": "RUNNING", "rule": "gitea/mongo", "createdAt": ledger.now_iso()}, tenant=tenant, new=True)
    ledger.record_event(tenant=tenant, reason="SyncSucceeded", message="m1", rule="gitea/mongo")
    as_process(0)
    assert [(t["taskId"], t["state"]) for t in snapshot.list_tasks(tenant)] == [(ids[1], "RUNNING"), (ids[0], "SUCCEEDED")]
    assert [e["message"] for e in snapshot.list_events(tenant)] == ["m1"]
    as_process(1)
    ledger.record_event(tenant=tenant, reason="SyncSucceeded", message="m2", rule="gitea/mongo")
    as_process(0)
    assert [e["message"] for e in snapshot.list_events(tenant)] == ["m2", "m1"]


def test_a_read_with_nothing_written_asks_redis_for_one_small_thing(processes, monkeypatch):
    tenant, as_process, clients = processes
    as_process(0)
    _target(tenant, "production")
    snapshot.list_targets(tenant)
    commands = []
    original = clients[0].execute_command
    monkeypatch.setattr(clients[0], "execute_command", lambda *a, **k: (commands.append(a[0]), original(*a, **k))[1])
    for _ in range(10):
        snapshot.list_targets(tenant)
    assert set(commands) == {"HGETALL"}


def test_what_is_held_is_answered_while_redis_does_not_answer(processes, monkeypatch):
    tenant, as_process, clients = processes
    as_process(0)
    _target(tenant, "production")
    snapshot.list_targets(tenant)

    def down(*_a, **_k):
        raise real_redis.ConnectionError("down")

    monkeypatch.setattr(clients[0], "execute_command", down)
    assert [t["env"] for t in snapshot.list_targets(tenant)] == ["production"]
    assert snapshot.stale_since(tenant) is not None

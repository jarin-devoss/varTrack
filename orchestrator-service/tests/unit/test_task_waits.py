"""
tests/unit/test_task_waits.py

A sync task says how long it waited: on the queue, for the sync locks and for a slot of a sync limit. The times are
kept with the task (app/ui/recorder.py), counted in the metrics, and sent by every sender of a task
(app/tasks/etl.py).
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

from app.pipeline import stage_sync
from app.pipeline.models import ETLResult
from app.tasks import etl
from app.ui import recorder

START = dict(tenant="acme", platform="gitea", datasource="mongo", trigger="webhook",
             repo_url="http://gitea/acme/configs.git", ref="main", revision="abc", dry_run=False)


def _started(**extra):
    with patch.object(recorder, "ledger") as ledger:
        ledger.repo_name.return_value = "acme/configs"
        ledger.now_iso.side_effect = lambda ts=None: f"iso:{ts}"
        return recorder.task_started("t1", **START, **extra)


# ── what the task records ─────────────────────────────────────────────────────

def test_a_task_keeps_when_it_was_received_and_queued_and_how_long_it_sat_on_the_queue():
    with patch.object(recorder.time, "time", return_value=1010.0):
        task = _started(received_at=995.0, queued_at=1008.0)
    assert task["receivedAt"] == "iso:995.0" and task["queuedAt"] == "iso:1008.0"
    assert task["createdAt"] == "iso:1010.0"
    assert task["waited"] == {"queue": 2.0}


def test_a_task_whose_sender_did_not_say_when_it_was_queued_has_no_queue_wait():
    task = _started()
    assert "waited" not in task and "queuedAt" not in task and "receivedAt" not in task


def test_a_task_back_from_the_queue_for_a_slot_has_no_queue_wait_of_its_own():
    with patch.object(recorder.time, "time", return_value=1100.0):
        task = _started(queued_at=1000.0, resumed=True)
    assert "waited" not in task            # its first start said how long it sat there


def test_the_waits_for_the_locks_and_for_a_slot_join_the_queue_wait():
    task = {"taskId": "t1", "waited": {"queue": 2.0}}
    recorder.waited(task, lock=0.4567, slot=12.0)
    assert task["waited"] == {"queue": 2.0, "lock": 0.457, "slot": 12.0}


def test_a_task_that_waited_for_neither_says_zero_for_both():
    task = {"taskId": "t1"}
    recorder.waited(task)
    assert task["waited"] == {"lock": 0.0, "slot": 0.0}


def test_a_task_with_no_record_has_nothing_to_add_its_waits_to():
    recorder.waited(None, lock=1.0, slot=1.0)       # no error


def test_the_public_task_shows_its_waits():
    from app.ui import views

    assert views.public_task({"taskId": "t1", "state": "SUCCEEDED", "waited": {"queue": 1.0, "lock": 0.0, "slot": 0.0}}
                             )["waited"] == {"queue": 1.0, "lock": 0.0, "slot": 0.0}


# ── the wait for the sync locks ───────────────────────────────────────────────

class _SlowLock:
    def __init__(self, seconds: float, acquired: bool = True) -> None:
        self.seconds, self.acquired = seconds, acquired

    def acquire(self) -> bool:
        time.sleep(self.seconds)
        return self.acquired


def _ledger_with(lock):
    ledger = MagicMock()
    ledger._redis.return_value.lock.return_value = lock
    return ledger


def test_the_time_spent_taking_a_lock_is_counted_for_the_task():
    stage_sync.reset_lock_waited()
    with patch("app.ui.ledger._redis", return_value=_ledger_with(_SlowLock(0.05))._redis.return_value):
        stage_sync._take("place-a", "mongo/default")
        stage_sync._take("place-b", "mongo/default")
    assert 0.08 <= stage_sync.lock_waited() < 1.0    # two locks of 0.05 s, added up (a clock tick of slack)


def test_a_new_task_starts_counting_from_zero():
    with patch("app.ui.ledger._redis", return_value=_ledger_with(_SlowLock(0.02))._redis.return_value):
        stage_sync._take("place-a", "mongo/default")
    assert stage_sync.lock_waited() > 0
    stage_sync.reset_lock_waited()
    assert stage_sync.lock_waited() == 0.0


def test_a_task_that_took_no_lock_waited_for_none():
    stage_sync.reset_lock_waited()
    assert stage_sync.lock_waited() == 0.0


def test_a_lock_that_was_not_got_still_counts_what_was_waited():
    import pytest

    stage_sync.reset_lock_waited()
    with patch("app.ui.ledger._redis", return_value=_ledger_with(_SlowLock(0.05, acquired=False))._redis.return_value):
        with pytest.raises(stage_sync.TargetBusy):
            stage_sync._take("place-a", "mongo/default")
    assert stage_sync.lock_waited() >= 0.04          # a clock tick of slack


# ── the task ──────────────────────────────────────────────────────────────────

def _run(queued_at: float):
    ctx = MagicMock(repo_url="http://gitea/acme/configs.git", ref="refs/heads/main", branch="main",
                    commit_sha="abc", platform="gitea", rule_config={}, parsed_payload={})
    recorder_double = MagicMock()
    with (
        patch.object(etl, "run_stage_payload", return_value=ctx),
        patch("app.pipeline.repo_overrides.apply_repo_overrides", side_effect=lambda c, t=None: c),
        patch.object(etl, "run_stage_etl", return_value=ETLResult()),
        patch.object(etl, "ui_recorder", recorder_double),
        patch.object(etl, "_wait_metric") as metric,
        patch.object(etl.process_webhook_task, "update_state"),
        patch("app.monitoring.tracer.start_webhook_span"),
    ):
        etl.process_webhook_task.run(
            platform="gitea", datasource="mongo", raw_payload="{}", headers={}, received_at=5.0,
            rule_config={}, tenant_id="default", queued_at=queued_at)
    return recorder_double, metric


def test_the_task_hands_the_recorder_when_it_was_received_and_queued_and_counts_the_queue_wait():
    recorder_double, metric = _run(queued_at=time.time() - 3.0)
    kwargs = recorder_double.task_started.call_args.kwargs
    assert kwargs["received_at"] == 5.0 and kwargs["queued_at"] > 0
    kind, seconds = metric.call_args.args
    assert kind == "queue" and 3.0 <= seconds < 10.0


def test_a_task_whose_sender_did_not_say_when_it_was_queued_counts_no_queue_wait():
    _, metric = _run(queued_at=0.0)
    metric.assert_not_called()


def test_every_sender_of_a_task_says_when_it_queued_it():
    """The senders are read as source: the gRPC servicer, the REST webhook, the dry run, the UI, the Git poll and the heal."""
    from pathlib import Path

    root = Path(etl.__file__).resolve().parent.parent
    for relative in ("grpc_server/server.py", "api/routers/webhooks.py", "api/routers/dry_run.py",
                     "api/routers/ui.py", "tasks/git_poll.py", "tasks/etl.py"):
        source = (root / relative).read_text(encoding="utf-8")
        assert '"queued_at"' in source, f"{relative} queues a task without saying when"


def test_the_metrics_have_the_queue_and_lock_waits():
    from app.monitoring.metrics import OrchestratorMetrics

    m = OrchestratorMetrics()
    m.observe_task_queue_wait(0.2)
    m.observe_task_lock_wait(0.0)
    from prometheus_client import generate_latest

    text = generate_latest(m._registry).decode()
    assert "vartrack_task_queue_wait_seconds_count 1.0" in text
    assert "vartrack_task_lock_wait_seconds_count 1.0" in text

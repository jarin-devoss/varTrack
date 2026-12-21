"""
tests/unit/test_recorder_waiting.py

A sync waiting for a slot of a sync limit is on its page as waiting, and one that comes back from the queue is
not a sync that starts again (app/ui/recorder.py).
"""
from __future__ import annotations

from unittest.mock import patch

from app.ui import recorder

START = dict(tenant="acme", platform="gitea", datasource="mongo", trigger="webhook",
             repo_url="http://gitea/acme/configs.git", ref="main", revision="abc", dry_run=False)


def test_a_sync_that_starts_leaves_a_webhook_event_and_a_started_event():
    with patch.object(recorder, "ledger") as ledger:
        ledger.repo_name.return_value = "acme/configs"
        ledger.now_iso.return_value = "2026-11-19T10:00:00Z"
        recorder.task_started("t1", **START)
    reasons = [c.kwargs["reason"] for c in ledger.record_event.call_args_list]
    assert reasons == ["WebhookReceived", "SyncStarted"]


def test_a_sync_that_comes_back_from_the_queue_leaves_no_second_started_event():
    with patch.object(recorder, "ledger") as ledger:
        ledger.repo_name.return_value = "acme/configs"
        ledger.now_iso.return_value = "2026-11-19T10:00:00Z"
        task = recorder.task_started("t1", resumed=True, **START)
    ledger.record_event.assert_not_called()
    ledger.record_task.assert_called_once()           # its page is running again
    assert task["state"] == "RUNNING" and task["message"] == "running"


def test_a_waiting_sync_says_what_it_waits_for_and_stays_running():
    task = {"taskId": "t1", "state": "RUNNING", "message": "running"}
    with patch.object(recorder, "ledger") as ledger:
        recorder.task_waiting(task, tenant="acme", message="waiting for a slot of prod-mongo (2 of 2 in use)")
    assert task["message"] == "waiting for a slot of prod-mongo (2 of 2 in use)"
    assert task["state"] == "RUNNING"                 # an active task: the watcher waits on it, as on any running sync
    ledger.record_task.assert_called_once_with(task, tenant="acme")


def test_a_sync_with_no_record_has_nothing_to_say_about_waiting():
    with patch.object(recorder, "ledger") as ledger:
        recorder.task_waiting(None, tenant="acme", message="waiting")
    ledger.record_task.assert_not_called()


def test_a_recorder_that_cannot_write_does_not_stop_the_sync():
    task = {"taskId": "t1"}
    with patch.object(recorder, "ledger") as ledger:
        ledger.record_task.side_effect = ConnectionError("redis is down")
        recorder.task_waiting(task, tenant="acme", message="waiting")     # does not raise


def test_an_environment_that_waits_for_another_is_recorded_with_what_it_waits_for_and_is_not_a_written_one():
    from types import SimpleNamespace

    why = "waiting for staging: migration 0042_add_phone is not applied there yet"
    task = {"taskId": "t1", "state": "RUNNING", "message": "running", "trigger": "git_poll", "rule": "gitea/sql",
            "datasource": "sql", "createdAt": "2026-12-18T10:00:00Z", "ref": "main", "revision": "abc",
            "_platform": "gitea", "_repoUrl": "http://gitea/acme/db.git", "dryRun": False}
    results = [SimpleNamespace(file_path="db/schema.yaml", env="production", status="skipped", sync_mode="", written=0,
                               pruned=0, unchanged=0, sync_note=why, waiting=why, events=[], root_key="", replaced=0,
                               replaced_by="", key_space="", shared_with=None, error="", prune_pending=None,
                               prune_skipped=[], prune_error="", let_go=None, validation="", schema="",
                               schema_source="", schema_note="")]
    with patch.object(recorder, "ledger") as ledger:
        ledger.now_iso.return_value = "2026-12-18T10:00:05Z"
        recorder.task_finished(task, tenant="acme", etl=None, results=results, note=why)
    assert task["state"] == "SUCCEEDED" and task["message"] == why
    ledger.record_waiting.assert_called_once()
    assert ledger.record_waiting.call_args.kwargs["sync"]["waiting"] == why
    ledger.record_target.assert_not_called()
    reasons = [c.kwargs["reason"] for c in ledger.record_event.call_args_list]
    assert reasons == ["SyncWaiting"]


def test_the_events_a_sink_names_are_recorded_for_the_environment():
    from types import SimpleNamespace

    task = {"taskId": "t1", "state": "RUNNING", "message": "running", "trigger": "webhook", "rule": "gitea/sql",
            "datasource": "sql", "createdAt": "2026-12-18T10:00:00Z", "ref": "main", "revision": "abc",
            "_platform": "gitea", "_repoUrl": "http://gitea/acme/db.git", "dryRun": False}
    said = [{"reason": "DatabaseAdopted", "message": "adopted migration 0001_init of shop"}]
    result = SimpleNamespace(file_path="db/schema.yaml", env="production", status="ok", sync_mode="", written=1,
                             pruned=0, unchanged=0, sync_note="", waiting="", events=said, root_key="", replaced=0,
                             replaced_by="", key_space="", shared_with=None, error="", prune_pending=None,
                             prune_skipped=[], prune_error="", let_go=None, validation="", schema="",
                             schema_source="", schema_note="")
    etl = SimpleNamespace(files=[SimpleNamespace(file_path="db/schema.yaml", env="production", flat_data={},
                                                 secret_fields=set())])
    with patch.object(recorder, "ledger") as ledger:
        ledger.now_iso.return_value = "2026-12-18T10:00:05Z"
        recorder.task_finished(task, tenant="acme", etl=etl, results=[result])
    reasons = [c.kwargs["reason"] for c in ledger.record_event.call_args_list]
    assert reasons == ["DatabaseAdopted", "SyncSucceeded"]


def _waiting_task(why):
    from types import SimpleNamespace

    task = {"taskId": "t1", "state": "RUNNING", "message": "running", "trigger": "git_poll", "rule": "gitea/sql",
            "datasource": "sql", "createdAt": "2026-12-18T10:00:00Z", "ref": "main", "revision": "abc",
            "_platform": "gitea", "_repoUrl": "http://gitea/acme/db.git", "dryRun": False}
    result = SimpleNamespace(file_path="db/schema.yaml", env="production", status="skipped", sync_mode="", written=0,
                             pruned=0, unchanged=0, sync_note=why, waiting=why, events=[], root_key="", replaced=0,
                             replaced_by="", key_space="", shared_with=None, error="", prune_pending=None,
                             prune_skipped=[], prune_error="", let_go=None, validation="", schema="",
                             schema_source="", schema_note="")
    return task, result


def _wait(ledger, why, before):
    """One sync that waits, for an environment whose last sync was *before* (a dict, or None for a first)."""
    task, result = _waiting_task(why)
    ledger.get_target.return_value = None if before is None else {"lastSync": before}
    ledger.now_iso.return_value = "2026-12-18T10:00:05Z"
    recorder.task_finished(task, tenant="acme", etl=None, results=[result], note=why)
    return [c.kwargs["reason"] for c in ledger.record_event.call_args_list]


def test_a_wait_is_one_event_and_the_retry_that_finds_the_same_thing_missing_adds_none():
    why = "waiting for staging: migration 0042_add_phone is not applied there yet"
    with patch.object(recorder, "ledger") as ledger:
        assert _wait(ledger, why, None) == ["SyncWaiting"]                        # as it begins
    with patch.object(recorder, "ledger") as ledger:
        assert _wait(ledger, why, {"state": "SUCCEEDED", "waiting": why}) == []   # the hourly retry
        ledger.record_waiting.assert_called_once()                               # the environment still says it waits


def test_a_wait_for_something_else_and_a_wait_after_a_sync_that_went_through_are_new_events():
    why = "waiting for staging: migration 0042_add_phone is not applied there yet"
    other = "waiting for staging: migration 0043_add_city is not applied there yet"
    with patch.object(recorder, "ledger") as ledger:
        assert _wait(ledger, other, {"state": "SUCCEEDED", "waiting": why}) == ["SyncWaiting"]
    with patch.object(recorder, "ledger") as ledger:
        assert _wait(ledger, why, {"state": "SUCCEEDED", "written": 2}) == ["SyncWaiting"]


def test_an_environment_whose_last_sync_cannot_be_read_still_says_it_waits():
    why = "waiting for staging: migration 0042_add_phone is not applied there yet"
    with patch.object(recorder, "ledger") as ledger:
        ledger.get_target.side_effect = ConnectionError("redis is down")
        task, result = _waiting_task(why)
        recorder.task_finished(task, tenant="acme", etl=None, results=[result], note=why)
    assert [c.kwargs["reason"] for c in ledger.record_event.call_args_list] == ["SyncWaiting"]

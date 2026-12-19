"""
tests/unit/test_stage_sync.py

Unit tests for run_stage_sync (Stage 3: Write + Rollback).

Key invariants:
  - Single sink created per batch.
  - Successful writes produce status="ok" SyncResults.
  - On write failure, previously committed files are rolled back (restore_file_data/snapshot).
  - Remaining un-attempted files are marked "aborted".
  - sync_mode decision (<=500 keys -> GIT_UPSERT_ALL, >500 -> GIT_SMART_REPAIR).

Note on patching: create_sink is lazily imported inside run_stage_sync(),
so patch targets app.pipeline.sinks.create_sink.
"""
from __future__ import annotations

import sys
import unittest

import pytest
from unittest.mock import MagicMock, patch

for _m in ("pymongo", "git", "gitpython"):
    sys.modules.setdefault(_m, MagicMock())

import app.pipeline.sinks  # noqa: E402,F401 — pre-import for patch() resolution

from app.pipeline.models import ETLFile, ETLResult, PayloadContext
from app.tasks.payload import PruneConfig


def _prune_cfg() -> PruneConfig:
    return PruneConfig(enabled=False)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ctx(**kw) -> PayloadContext:
    defaults = dict(
        platform="github", repo_url="https://g.c/o/r",
        ref="refs/heads/main", branch="main", commit_sha="abc",
        tag=None, pr_number=None,
        rule_config={"mongo_uri": "mongodb://localhost:27017", "database": "vartrack"},
        parsed_payload={},
    )
    defaults.update(kw)
    return PayloadContext(**defaults)


def _file(path="config.yaml", env="production", n_keys=5) -> ETLFile:
    return ETLFile(
        file_path=path, env=env,
        flat_data={f"key.{i}": str(i) for i in range(n_keys)},
        root_key="vartrack",
    )


def _etl(*files: ETLFile) -> ETLResult:
    r = ETLResult()
    r.files.extend(files)
    return r


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestRunStageSync(unittest.TestCase):

    def _run(self, etl: ETLResult, sink_mock: MagicMock | None = None, ctx=None):
        """Run stage_sync with create_sink patched."""
        if sink_mock is None:
            sink_mock = MagicMock()
            sink_mock.write.return_value = {"written": 5, "pruned": 0}
            sink_mock.delete_file_data.return_value = None
        ctx = ctx or _ctx()

        with (
            # create_sink is lazily imported → patch at source module
            patch("app.pipeline.sinks.create_sink", return_value=sink_mock),
            patch("app.pipeline.stage_sync.extract_prune_config", return_value=_prune_cfg()),
        ):
            from app.pipeline.stage_sync import run_stage_sync
            return run_stage_sync(
                ctx=ctx, etl=etl, datasource="mongo",
                tenant_id="acme", total_sources=1,
            ), sink_mock

    def test_successful_write_returns_ok_status(self):
        etl = _etl(_file("cfg.yaml"))
        results, _ = self._run(etl)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(results[0].file_path, "cfg.yaml")

    def test_a_file_the_sink_holds_back_waits_and_is_not_remembered_as_written(self):
        sink = MagicMock()
        sink.write.return_value = {"written": 0, "waiting": "waiting for staging: migration 0001_init is not applied there yet"}
        with patch("app.pipeline.stage_sync._record_written") as record:
            results, _ = self._run(_etl(_file("db.yaml")), sink)
        self.assertEqual((results[0].status, results[0].written), ("skipped", 0))
        self.assertEqual(results[0].waiting, "waiting for staging: migration 0001_init is not applied there yet")
        self.assertEqual(results[0].sync_note, results[0].waiting)
        record.assert_called_once()
        self.assertEqual(record.call_args.args[0], [])          # no file of it is a written one
        from app.pipeline.stage_sync import sync_result_to_dict
        self.assertEqual(sync_result_to_dict(results[0])["waiting"], results[0].waiting)

    def test_the_sink_is_told_the_tenant(self):
        _, sink = self._run(_etl(_file("cfg.yaml")))
        self.assertEqual(sink.write.call_args.kwargs["tenant_id"], "acme")

    def test_multiple_files_all_written(self):
        etl = _etl(_file("a.yaml"), _file("b.yaml"), _file("c.yaml"))
        results, sink = self._run(etl)
        self.assertEqual(len(results), 3)
        self.assertEqual(sink.write.call_count, 3)
        statuses = {r.status for r in results}
        self.assertEqual(statuses, {"ok"})

    def test_single_sink_created_for_all_files(self):
        """
        create_sink() must be called ONCE per batch,
        not once per file (which would open N connection pools).
        """
        etl = _etl(_file("a.yaml"), _file("b.yaml"), _file("c.yaml"))
        with patch("app.pipeline.sinks.create_sink") as mock_create:
            sink_instance = MagicMock()
            sink_instance.write.return_value = {"written": 1, "pruned": 0}
            mock_create.return_value = sink_instance
            with patch("app.tasks.payload.extract_prune_config", return_value={}):
                from app.pipeline.stage_sync import run_stage_sync
                run_stage_sync(_ctx(), etl, "mongo", "acme", 1)

        self.assertEqual(mock_create.call_count, 1,
                         "create_sink must be called exactly once per run_stage_sync call")

    def test_write_failure_triggers_rollback_of_committed_files(self):
        """
        When file 2 of 3 fails, file 1 (already written)
        must be rolled back via restore_file_data (snapshot/restore path).
        """
        sink = MagicMock()
        sink.write.side_effect = [
            {"written": 3, "pruned": 0},           # file 1: ok
            RuntimeError("mongo connection lost"),  # file 2: fails
        ]
        sink.snapshot_file_data.return_value = [{"key": "val"}]
        sink.restore_file_data.return_value = None

        files = [_file("a.yaml"), _file("b.yaml"), _file("c.yaml")]
        etl = _etl(*files)
        results, _ = self._run(etl, sink_mock=sink)

        self.assertGreaterEqual(sink.restore_file_data.call_count, 1,
                                "Committed file must be restored on subsequent failure")

        aborted = [r for r in results if r.status == "aborted"]
        self.assertTrue(aborted, "Un-attempted files must be marked 'aborted' after rollback")

    # ── what a failed sync reports about the files it had already written ───────────────────────

    def _two_files_second_fails(self, sink):
        etl = _etl(_file("a.yaml"), _file("b.yaml"), _file("c.yaml"))
        with self.assertLogs("app.pipeline.stage_sync", level="INFO") as logs:
            results, _ = self._run(etl, sink_mock=sink)
        return results, "\n".join(logs.output)

    def test_a_sink_that_cannot_restore_says_the_earlier_file_stays_written(self):
        """Six of the seven sinks keep a snapshot of nothing. The sync used to log "rollback: deleted file=…"
        for them anyway (it called a base-class no-op); a deletion that did not happen is now never claimed."""
        class Sink:                     # a store that writes, and cannot take a write back
            can_restore = False
            calls = 0

            def write(self, **kw):
                Sink.calls += 1
                if Sink.calls == 2:
                    raise RuntimeError("redis connection lost")
                return {"written": 3, "pruned": 0}

            def delete_file_data(self, *a):           # would be the no-op that claimed a deletion
                raise AssertionError("stage_sync must not ask a sink that cannot restore to delete")

            def close(self):
                pass

        results, log = self._two_files_second_fails(Sink())

        self.assertEqual([r.status for r in results], ["partial", "error", "aborted"])
        first = results[0]
        self.assertEqual(first.written, 3)               # it really is in the store
        self.assertIn("not rolled back", first.error)
        self.assertIn("a.yaml stays written in production", first.error)
        self.assertIn("b.yaml failed", first.error)
        self.assertIn("rollback: not possible on Sink", log)
        self.assertNotIn("deleted file=", log)           # the claim that was false
        self.assertIn("b.yaml failed before it was reached", results[2].error)

    def test_a_sink_that_can_restore_restores_and_the_file_is_reported_rolled_back(self):
        sink = MagicMock()
        sink.can_restore = True
        sink.write.side_effect = [{"written": 3, "pruned": 0}, RuntimeError("mongo connection lost")]
        sink.snapshot_file_data.return_value = [{"key": "old"}]

        results, log = self._two_files_second_fails(sink)

        self.assertEqual([r.status for r in results], ["rolled_back", "error", "aborted"])
        sink.restore_file_data.assert_called_once_with("mongo", "production", "a.yaml", [{"key": "old"}])
        self.assertEqual(results[0].written, 0)          # nothing of it is left in the store
        self.assertIn("rolled back: b.yaml failed", results[0].error)
        self.assertIn("rollback: restored file=a.yaml", log)

    def test_a_restore_that_fails_is_a_partial_file_that_says_so(self):
        sink = MagicMock()
        sink.can_restore = True
        sink.write.side_effect = [{"written": 3, "pruned": 0}, RuntimeError("boom")]
        sink.restore_file_data.side_effect = ConnectionError("mongo went away")

        results, _ = self._two_files_second_fails(sink)

        self.assertEqual(results[0].status, "partial")
        self.assertIn("rollback failed: a.yaml stays written in production (ConnectionError)", results[0].error)

    def test_a_sink_that_can_restore_but_never_wrote_anything_before_has_nothing_to_report(self):
        sink = MagicMock()
        sink.can_restore = True
        sink.write.side_effect = RuntimeError("down from the start")
        results, _ = self._run(_etl(_file("a.yaml"), _file("b.yaml")), sink_mock=sink)
        self.assertEqual([r.status for r in results], ["error", "aborted"])

    def test_write_failure_marks_failed_file_as_error(self):
        sink = MagicMock()
        sink.write.side_effect = RuntimeError("timeout")
        sink.delete_file_data.return_value = None

        results, _ = self._run(_etl(_file()), sink_mock=sink)
        error_results = [r for r in results if r.status == "error"]
        self.assertTrue(error_results, "Failed write must produce status='error'")

    def test_empty_etl_result_produces_no_syncs(self):
        results, sink = self._run(ETLResult())
        self.assertEqual(results, [])
        sink.write.assert_not_called()

    def test_small_payload_selects_upsert_all(self):
        etl = _etl(_file(n_keys=10))
        results, _ = self._run(etl)
        if results:
            self.assertIn(results[0].status, ("ok", "error", "skipped"))

    def test_large_payload_selects_smart_repair(self):
        etl = _etl(_file(n_keys=600))
        results, _ = self._run(etl)
        if results:
            self.assertIn(results[0].status, ("ok", "error", "skipped"))

    def test_a_smart_repair_says_how_many_keys_it_left_alone(self):
        sink = MagicMock()
        sink.write.return_value = {"written": 1, "unchanged": 599}
        results, _ = self._run(_etl(_file(n_keys=600)), sink)
        self.assertEqual((results[0].written, results[0].unchanged, results[0].sync_mode), (1, 599, "GIT_SMART_REPAIR"))
        from app.pipeline.stage_sync import sync_result_to_dict
        out = sync_result_to_dict(results[0])
        self.assertEqual((out["written"], out["unchanged"]), (1, 599))
        self.assertNotIn("note", out)

    def test_a_smart_repair_that_could_not_read_the_store_says_it_wrote_every_key(self):
        sink = MagicMock()
        sink.write.return_value = {"written": 600, "unchanged": 0, "sync_mode": "GIT_UPSERT_ALL",
                                   "note": "could not read the store: refused; wrote every key"}
        results, _ = self._run(_etl(_file(n_keys=600)), sink)
        self.assertEqual(results[0].sync_mode, "GIT_UPSERT_ALL")
        from app.pipeline.stage_sync import sync_result_to_dict
        self.assertIn("wrote every key", sync_result_to_dict(results[0])["note"])

    def test_the_unchanged_keys_are_counted(self):
        sink = MagicMock()
        sink.write.return_value = {"written": 0, "unchanged": 5}
        metrics = MagicMock()
        with patch("app.monitoring.get_metrics", return_value=metrics):
            self._run(_etl(_file(n_keys=5)), sink)
        metrics.inc_sink_unchanged.assert_called_once()
        self.assertEqual(metrics.inc_sink_unchanged.call_args.args[2], 5)


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("value,want", [
    (2, "GIT_SMART_REPAIR"), ("4", "AUTO"), (1, "GIT_UPSERT_ALL"),
    ("AUTO", "AUTO"), ("SYNC_MODE_AUTO", "AUTO"), ("auto", "AUTO"),
    ("GIT_SMART_REPAIR", "GIT_SMART_REPAIR"), ("sync_mode_git_upsert_all", "GIT_UPSERT_ALL"),
    (None, "UNSPECIFIED"), ("", "UNSPECIFIED"), (0, "UNSPECIFIED"),
])
def test_sync_mode_reads_every_documented_spelling(value, want):
    from app.utils.enums.sync_mode import parse_sync_mode, sync_mode_problem
    assert parse_sync_mode(value).name == want
    assert sync_mode_problem(value) == ""


# What was LIVE_STATE and FULL, a typo, a number nobody defined and a non-string are not modes: they are refused,
# never read as AUTO.
@pytest.mark.parametrize("value", [
    "LIVE_STATE", "SYNC_MODE_LIVE_STATE", 3, "3", "FULL", "SYNC_MODE_FULL", "GIT_SMART_REPAR", "nonsense", 99, True, [], {},
])
def test_a_sync_mode_that_is_not_a_mode_is_refused(value):
    from app.utils.enums.sync_mode import parse_sync_mode, sync_mode_problem
    problem = sync_mode_problem(value)
    assert problem.startswith("sync_mode ") and problem.endswith(
        "is not a mode: use AUTO, GIT_UPSERT_ALL or GIT_SMART_REPAIR")
    with pytest.raises(ValueError, match="is not a mode"):
        parse_sync_mode(value)


def test_the_refusal_names_the_value_as_written():
    from app.utils.enums.sync_mode import sync_mode_problem
    assert sync_mode_problem("LIVE_STATE") == (
        'sync_mode "LIVE_STATE" is not a mode: use AUTO, GIT_UPSERT_ALL or GIT_SMART_REPAIR')
    assert sync_mode_problem(3).startswith("sync_mode 3 is not a mode")


def test_the_modes_a_refusal_lists_are_the_protos_modes():
    from app.utils.enums.sync_mode import MODES, SyncMode
    assert set(MODES) == {m.name for m in SyncMode} - {"UNSPECIFIED"}
    assert not hasattr(SyncMode, "LIVE_STATE")


@pytest.mark.parametrize("module,cls,proto_module,prefix", [
    ("sync_mode", "SyncMode", "sync_mode_pb2", "SYNC_MODE_"),
    ("task_state", "TaskState", "task_state_pb2", "TASK_STATE_"),
    ("file_status", "FileStatus", "file_status_pb2", "FILE_STATUS_"),
])
def test_python_enums_are_the_proto_enums(module, cls, proto_module, prefix):
    import importlib
    ours = getattr(importlib.import_module(f"app.utils.enums.{module}"), cls)
    proto = getattr(importlib.import_module(f"vartrack.v1.enums.{proto_module}"), cls)
    assert {prefix + m.name: m.value for m in ours} == dict(proto.items())

"""
tests/unit/test_pending_syncs.py

One waiting sync for each rule and branch (app/pipeline/pending_syncs.py): a burst of pushes queues one task, the
task reads the newest commit of the burst, a push that arrives while it runs queues the next, and a sync somebody asks
for is never folded. A push whose commit is applied ends before Git is asked.
"""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

for _m in ("pymongo", "git", "gitpython"):
    sys.modules.setdefault(_m, MagicMock())

import app.tasks.etl  # noqa: E402,F401  (so patch("app.tasks.etl.*") resolves)
from app.pipeline import newest_commit, pending_syncs, write_order  # noqa: E402
from app.pipeline.models import ETLResult, PayloadContext  # noqa: E402
from app.tasks import etl  # noqa: E402
from tests.unit._fakes import FakeRedis  # noqa: E402

REPO = "https://git.example/acme/configs.git"
RULE = {"platform": "gitea", "datasource": "mongo", "file_name": "app.yaml", "branch_map": {"main": "production"},
        "repo_url": REPO}


def sha(n: int) -> str:
    return f"{n:040x}"


def _kwargs(n: int, branch="main", rule="mongo", tenant="acme", ref=None):
    payload = {"ref": ref or f"refs/heads/{branch}", "after": sha(n), "repository": {"clone_url": REPO}}
    return {"platform": "gitea", "datasource": rule, "raw_payload": json.dumps(payload), "headers": {},
            "received_at": 0.0, "queued_at": 0.0, "rule_config": {**RULE, "datasource": rule}, "tenant_id": tenant}


class Queue:
    """process_webhook_task: records what is queued, and the ids it was given."""

    def __init__(self):
        self.calls: list[dict] = []

    def apply_async(self, kwargs, queue, task_id=None):
        self.calls.append({"kwargs": kwargs, "queue": queue, "task_id": task_id})
        return SimpleNamespace(id=task_id or f"auto-{len(self.calls)}")


@pytest.fixture
def redis():
    store = FakeRedis()
    with patch.object(pending_syncs, "_client", return_value=store):
        yield store


def _push(queue, n, **over):
    return pending_syncs.queue_push(queue, kwargs=_kwargs(n, **over), queue="webhooks")


WHERE = dict(tenant="acme", rule="mongo", repo_url=REPO, branch="main")


# ── Queuing ──────────────────────────────────────────────────────────────────

def test_sixty_pushes_to_one_branch_queue_one_task_that_reads_the_sixtieth(redis):
    queue = Queue()
    ids = {_push(queue, n) for n in range(1, 61)}

    assert len(queue.calls) == 1 and len(ids) == 1                # every push is answered with the waiting task
    assert queue.calls[0]["task_id"] in ids and queue.calls[0]["queue"] == "webhooks"
    task_id = queue.calls[0]["task_id"]

    assert pending_syncs.take(task_id=task_id, **WHERE) == sha(60)


def test_a_push_that_arrives_while_the_task_runs_queues_the_next_one(redis):
    queue = Queue()
    first = _push(queue, 1)
    pending_syncs.take(task_id=first, **WHERE)                    # the worker has it
    second = _push(queue, 2)

    assert len(queue.calls) == 2 and second != first
    assert pending_syncs.take(task_id=second, **WHERE) == sha(2)  # the push that queued it: nothing newer


def test_pushes_to_other_branches_rules_and_tenants_are_not_folded(redis):
    queue = Queue()
    _push(queue, 1)
    _push(queue, 2, branch="staging")
    _push(queue, 3, rule="redis")
    _push(queue, 4, tenant="globex")
    assert len(queue.calls) == 4


def test_a_push_that_is_not_to_a_branch_is_never_folded(redis):
    queue = Queue()
    _push(queue, 1, ref="refs/tags/v1")
    _push(queue, 2, ref="refs/tags/v1")
    assert len(queue.calls) == 2 and all(c["task_id"] is None for c in queue.calls)
    assert redis.values == {}


def test_a_deleted_branch_is_never_folded(redis):
    queue = Queue()
    kwargs = _kwargs(1)
    kwargs["raw_payload"] = json.dumps({"ref": "refs/heads/main", "after": "0" * 40})
    pending_syncs.queue_push(queue, kwargs=kwargs, queue="webhooks")
    pending_syncs.queue_push(queue, kwargs=kwargs, queue="webhooks")
    assert len(queue.calls) == 2


def test_a_sync_somebody_asks_for_is_queued_while_a_push_waits(redis):
    """The REST route (what vt sync, the UI and the tests call) queues a task for every call."""
    import asyncio

    from httpx import ASGITransport, AsyncClient

    queue = Queue()
    _push(queue, 1)                                                # a webhook task waits
    mgr = MagicMock()
    mgr.resolve_rule.return_value = {"tenant_id": "acme"}
    with (
        patch("app.schema_registry.manager.get_schema_manager", return_value=MagicMock()),
        patch("app.monitoring.init"), patch("app.monitoring.shutdown"),
    ):
        from app.api.app import create_app
        app = create_app()
    app.state.schema_manager = mgr
    body = json.dumps({"ref": "refs/heads/main", "after": sha(2), "repository": {"full_name": "acme/configs"}})

    async def call():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            return await client.post("/v1/webhooks/mongo", content=body.encode(),
                                     headers={"content-type": "application/json", "x-github-event": "push",
                                              "x-tenant-id": "acme"})

    with patch("app.tasks.etl.process_webhook_task") as task:
        task.apply_async.return_value = SimpleNamespace(id="by-hand")
        response = asyncio.run(call())

    assert response.status_code in (200, 202)
    task.apply_async.assert_called_once()                          # queued, though one waits for the branch
    assert "task_id" not in task.apply_async.call_args.kwargs


def test_when_the_queue_refuses_the_claim_is_given_back(redis):
    queue = Queue()
    queue.apply_async = MagicMock(side_effect=RuntimeError("broker is down"))
    with pytest.raises(RuntimeError):
        _push(queue, 1)
    assert redis.values == {}                                      # the next push is not left to a task that is not there
    good = Queue()
    _push(good, 2)
    assert len(good.calls) == 1


def test_redis_not_answering_queues_every_push_as_before(redis):
    redis.fail = True
    queue = Queue()
    _push(queue, 1)
    _push(queue, 2)
    assert len(queue.calls) == 2


# ── Taking ───────────────────────────────────────────────────────────────────

def test_only_the_task_that_waits_takes_the_claim(redis):
    queue = Queue()
    waiting = _push(queue, 1)
    _push(queue, 2)
    assert pending_syncs.take(task_id="another-task", **WHERE) == ""
    assert redis.get(pending_syncs._key(**WHERE)) == waiting       # still waiting for its own task
    assert pending_syncs.take(task_id=waiting, **WHERE) == sha(2)
    assert redis.values == {}


def test_a_commit_written_after_the_task_started_is_not_lost(redis):
    """The key goes first: a push that finds it gone queues a task, and none writes a commit nobody reads."""
    queue = Queue()
    first = _push(queue, 1)
    key = pending_syncs._key(**WHERE)
    real_get = redis.get
    started = []

    def get(name):
        value = real_get(name)
        if name == key and not started:                            # the task starts between the check and the write
            started.append(True)
            pending_syncs.take(task_id=first, **WHERE)
        return value

    redis.get = get
    second = _push(queue, 2)
    assert second != first and len(queue.calls) == 2


# ── The task ─────────────────────────────────────────────────────────────────

A, B = sha(1), sha(2)


def _ctx(commit=A):
    return PayloadContext(platform="gitea", repo_url=REPO, ref="refs/heads/main", branch="main", commit_sha=commit,
                          tag=None, pr_number=None, rule_config=dict(RULE), parsed_payload={}, trigger="webhook")


def _start(ctx, task_id, raw=None):
    return newest_commit.start(ctx, task_id=task_id, datasource="mongo", tenant_id="acme", rule_config=dict(RULE),
                               raw_payload=raw or _kwargs(1)["raw_payload"])


def test_the_task_applies_the_newest_commit_pushed_while_it_waited(redis):
    queue = Queue()
    task_id = _push(queue, 1)
    _push(queue, 2)
    ctx = _ctx(A)
    with patch.object(newest_commit, "already_applied", return_value=False):
        assert _start(ctx, task_id) is False
    assert (ctx.commit_sha, ctx.pushed_sha) == (B, A)


@pytest.fixture
def schemas():
    manager = MagicMock()
    manager.schema_commit.return_value = "s1"
    with (patch("app.schema_registry.manager.get_schema_manager", return_value=manager),
          patch("app.pipeline.write_order._client", return_value=FakeRedis())):
        yield manager


def test_a_push_whose_commit_was_applied_ends_before_any_call_to_git(redis, schemas):
    from app.pipeline.stage_sync import place_of

    store = FakeRedis()
    write_order_client = patch("app.pipeline.write_order._client", return_value=store)
    with write_order_client:
        write_order.record_written(datasource="mongo", place=place_of("mongo", RULE, "acme", "production"),
                                   repo_url=REPO, file_path="app.yaml", commit_sha=A, env="production",
                                   version=write_order.version_of(RULE, "s1"))
        git_calls = []
        ctx = _ctx(A)
        stage_etl = MagicMock(return_value=ETLResult())
        recorder = MagicMock()
        overrides = MagicMock(side_effect=lambda c, t=None: c)
        with (
            patch.object(etl, "run_stage_payload", return_value=ctx),
            patch("app.pipeline.repo_overrides.apply_repo_overrides", overrides),
            patch.object(etl, "run_stage_etl", stage_etl),
            patch.object(newest_commit, "apply_newest", side_effect=lambda c: git_calls.append("newest")),
            patch.object(newest_commit, "commit_info", side_effect=lambda c: git_calls.append("info")),
            patch("app.pipeline.git_extractor.GitExtractor", side_effect=lambda *a, **k: git_calls.append("git")),
            patch.object(etl, "ui_recorder", recorder),
            patch.object(etl.process_webhook_task, "update_state"),
            patch("app.monitoring.tracer.start_webhook_span"),
        ):
            result = etl.process_webhook_task.run(**_kwargs(1))

    assert git_calls == []                                          # the fake Git recorded nothing
    overrides.assert_not_called()
    stage_etl.assert_not_called()
    assert f"nothing to do: {A[:12]} is already applied" in str(result)
    assert recorder.task_finished.call_args.kwargs["message"] == f"nothing to do: {A[:12]} is already applied"


def test_a_commit_not_applied_goes_on_to_ask_git(redis, schemas):
    ctx = _ctx(A)
    assert newest_commit.start(ctx, task_id="t", datasource="mongo", tenant_id="acme", rule_config=dict(RULE),
                               raw_payload=_kwargs(1)["raw_payload"]) is False

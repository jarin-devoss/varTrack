"""ProcessPush: a push names a platform and no rule; every rule of the platform that reads the repository gets a sync."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

grpc = pytest.importorskip("grpc")

from app.api import tokens  # noqa: E402
from app.grpc_server.server import PROTO_AVAILABLE, OrchestratorServicer  # noqa: E402

pytestmark = pytest.mark.skipif(not PROTO_AVAILABLE, reason="proto stubs not generated")


def _rule(datasource, repositories=None, **extra):
    rule = {"platform": "github", "datasource": datasource, "tenant_id": "acme"}
    if repositories is not None:
        rule["repositories"] = repositories
    return {**rule, **extra}


def _request(repo="acme/configs", platform="github", payload=None):
    body = payload if payload is not None else json.dumps({"ref": "refs/heads/main", "repository": {"full_name": repo}})
    request = MagicMock(platform=platform, raw_payload=body, headers={}, received_at=None)
    return request


def _push(rules, request=None, grant=None):
    """Run ProcessPush against *rules*; returns (response, context, the process_webhook_task mock)."""
    servicer = OrchestratorServicer(platform_rules=lambda platform: [r for r in rules if r["platform"] == platform])
    ctx = MagicMock()
    ids = iter(f"t-{i}" for i in range(1, 50))
    marker = tokens.set_current_grant(grant) if grant is not None else None
    try:
        with patch("app.tasks.etl.process_webhook_task") as task, patch("app.pipeline.push_attempts.accepted") as accepted:
            task.apply_async.side_effect = lambda **_: MagicMock(id=next(ids))
            response = servicer.ProcessPush(request or _request(), ctx)
    finally:
        if marker is not None:
            tokens.reset_current_grant(marker)
    return response, ctx, task, accepted


def test_a_push_read_by_three_rules_queues_three_tasks():
    rules = [_rule("mongo", ["acme/*"]), _rule("redis", ["acme/configs"]), _rule("mongo", ["acme/*"], name="mongo-kv")]
    response, ctx, task, accepted = _push(rules)

    assert task.apply_async.call_count == 3
    assert sorted(q.rule for q in response.queued) == ["mongo", "mongo-kv", "redis"]
    assert len({q.task_id for q in response.queued}) == 3
    assert accepted.call_count == 3
    ctx.set_code.assert_not_called()


def test_each_task_carries_its_rule_the_payload_and_the_tenant():
    _, _, task, _ = _push([_rule("mongo", ["acme/*"])])
    kwargs = task.apply_async.call_args.kwargs["kwargs"]
    assert kwargs["platform"] == "github" and kwargs["datasource"] == "mongo"
    assert kwargs["tenant_id"] == "acme"
    assert json.loads(kwargs["raw_payload"])["repository"]["full_name"] == "acme/configs"
    assert task.apply_async.call_args.kwargs["queue"] == "webhooks"


def test_a_push_no_rule_reads_queues_nothing_and_says_so():
    response, ctx, task, _ = _push([_rule("mongo", ["other/*"])])

    task.apply_async.assert_not_called()
    assert list(response.queued) == []
    assert "no rule reads acme/configs" in response.message
    ctx.set_code.assert_not_called()    # not an error: the sender has nothing to retry


def test_a_repository_a_rule_does_not_allow_is_not_queued_for_that_rule():
    rules = [_rule("mongo", ["acme/*"]), _rule("redis", ["acme/*"], exclude_repositories=["acme/configs"]),
             _rule("kv", ["elsewhere/*"])]
    response, _, task, _ = _push(rules)

    assert [q.rule for q in response.queued] == ["mongo"]
    assert task.apply_async.call_count == 1


def test_a_rule_that_names_no_repository_reads_no_push():
    # check_repository lets such a rule take whatever it is sent; with no rule named by the sender it would read every push
    response, _, task, _ = _push([_rule("mongo")])
    task.apply_async.assert_not_called()
    assert list(response.queued) == []


def test_a_rule_that_names_no_repository_but_has_a_repo_url_reads_that_one():
    rule = _rule("mongo", repo_url="https://git.example/acme/configs.git")
    response, _, _, _ = _push([rule])
    assert [q.rule for q in response.queued] == ["mongo"]


def test_a_payload_that_is_not_json_is_read_by_nobody():
    response, _, task, _ = _push([_rule("mongo", ["acme/*"])], _request(payload="not json"))
    task.apply_async.assert_not_called()
    assert list(response.queued) == []


def test_a_rule_whose_tenants_own_nothing_of_the_push_is_skipped():
    rules = [_rule("mongo", ["acme/*"]), _rule("redis", ["acme/*"])]
    answers = iter(["acme", None])
    with patch("app.tenants.tenant_of_push", side_effect=lambda rule, repos: next(answers)):
        response, _, task, _ = _push(rules)
    assert task.apply_async.call_count == 1
    assert [q.rule for q in response.queued] == ["mongo"]


def test_a_push_a_rule_reads_but_no_tenant_owns_says_who_it_lacks():
    with patch("app.tenants.tenant_of_push", return_value=None):
        response, ctx, task, _ = _push([_rule("mongo", ["acme/*"])])
    task.apply_async.assert_not_called()
    assert "no declared tenant owns acme/configs" in response.message
    ctx.set_code.assert_not_called()


def test_a_rule_listed_twice_is_queued_once():
    rule = _rule("mongo", ["acme/*"])
    response, _, task, _ = _push([rule, dict(rule)])
    assert task.apply_async.call_count == 1
    assert len(response.queued) == 1


def test_rules_of_other_platforms_are_not_asked_about():
    rules = [_rule("mongo", ["acme/*"]), {**_rule("redis", ["acme/*"]), "platform": "gitea"}]
    response, _, _, _ = _push(rules)
    assert [q.rule for q in response.queued] == ["mongo"]


class TestTheGrant:
    def test_a_grant_for_another_platform_is_refused(self):
        _, ctx, task, _ = _push([_rule("mongo", ["acme/*"])], grant=tokens.Grant("sync", "gateway", platform="gitea"))
        ctx.set_code.assert_called_with(grpc.StatusCode.PERMISSION_DENIED)
        task.apply_async.assert_not_called()

    def test_a_grant_that_names_one_rule_is_refused(self):
        grant = tokens.Grant("sync", "gateway", platform="github", datasource="mongo")
        _, ctx, task, _ = _push([_rule("mongo", ["acme/*"])], grant=grant)
        ctx.set_code.assert_called_with(grpc.StatusCode.PERMISSION_DENIED)
        task.apply_async.assert_not_called()

    def test_a_grant_for_the_platform_alone_is_accepted(self):
        response, ctx, task, _ = _push([_rule("mongo", ["acme/*"])], grant=tokens.Grant("sync", "gateway", platform="github"))
        ctx.set_code.assert_not_called()
        assert task.apply_async.call_count == 1


def test_a_push_that_cannot_be_queued_is_answered_unavailable_so_it_is_delivered_again():
    servicer = OrchestratorServicer(platform_rules=lambda platform: [_rule("mongo", ["acme/*"])])
    ctx = MagicMock()
    with patch("app.tasks.etl.process_webhook_task") as task, patch("app.pipeline.push_attempts.accepted") as accepted:
        task.apply_async.side_effect = RuntimeError("broker is down")
        with patch("app.pipeline.pending_syncs.claim", return_value=("t-1", True)), \
                patch("app.pipeline.pending_syncs.release"):
            response = servicer.ProcessPush(_request(), ctx)

    ctx.set_code.assert_called_once_with(grpc.StatusCode.UNAVAILABLE)
    assert list(response.queued) == []
    accepted.assert_not_called()             # nothing was queued, so nothing is held back from the Git poll

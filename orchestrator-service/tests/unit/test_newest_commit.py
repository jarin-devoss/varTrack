"""
tests/unit/test_newest_commit.py

A push to a branch applies the branch's newest commit (app/pipeline/newest_commit.py): which syncs may, which commit
they then read, and when a push finds its commit applied already and has nothing to do.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

for _m in ("pymongo", "git", "gitpython"):
    sys.modules.setdefault(_m, MagicMock())

from app.pipeline import newest_commit, write_order  # noqa: E402
from app.pipeline.models import ETLResult, PayloadContext  # noqa: E402
from app.tasks import etl  # noqa: E402
from tests.unit._fakes import FakeRedis  # noqa: E402

A = "a" * 40          # the older commit
B = "b" * 40          # the newer one: a descendant of A
OTHER = "d" * 40      # on a rewritten branch: no history with either
REPO = "https://git.example/acme/configs.git"
RULE = {"platform": "gitea", "datasource": "mongo", "file_name": "app.yaml", "branch_map": {"main": "production"}}


def _ctx(commit=A, rule=None, **over):
    values = dict(platform="gitea", repo_url=REPO, ref="refs/heads/main", branch="main", commit_sha=commit, tag=None,
                  pr_number=None, rule_config=dict(rule or RULE), parsed_payload={})
    values.update(over)
    return PayloadContext(**values)


class Mirrors:
    """A linear history A < B; OTHER is related to neither."""
    order = [A, B]

    def __init__(self, known=(A, B, OTHER), missing=()):
        self.known, self.missing = set(known), set(missing)

    def ensure(self, url, token):
        pass

    def has_commit(self, url, sha):
        return sha in self.known

    def fetch(self, url, token, sha=None, ref=None):
        if sha in self.missing:
            raise RuntimeError(f"commit {sha} not found")
        self.known.add(sha)

    def is_ancestor(self, url, ancestor, descendant):
        if OTHER in (ancestor, descendant):
            return False
        return self.order.index(ancestor) <= self.order.index(descendant)

    def commit_info(self, url, sha):
        return "change b", "Dana"


def _head(sha=None, error=None, mirrors=None):
    """Patches: the branch's head on the Git server, and the mirror."""
    asked = []

    def get_commit_sha(repo_url, branch, *, token=None, fresh=False):
        asked.append((branch, fresh))
        if error:
            raise error
        return sha

    patches = [
        patch("app.pipeline.git_extractor.GitExtractor", return_value=SimpleNamespace(get_commit_sha=get_commit_sha)),
        patch("app.pipeline.git_credentials.credential_for", return_value=None),
        patch("app.utils.git.mirror.get_default_mirrors", return_value=mirrors or Mirrors()),
    ]
    return patches, asked


def _apply(ctx, patches):
    for p in patches:
        p.start()
    try:
        return newest_commit.apply_newest(ctx)
    finally:
        for p in reversed(patches):
            p.stop()


# ── Which syncs may apply a newer commit ─────────────────────────────────────

@pytest.mark.parametrize("trigger,expected", [
    ("webhook", True), ("git_poll", True), ("ui", False), ("self_heal", False), ("cli", False)])
def test_only_a_push_applies_the_newest_commit(trigger, expected):
    assert newest_commit.applies(_ctx(), trigger, dry_run=False) is expected


@pytest.mark.parametrize("ctx", [
    _ctx(ref="refs/tags/v1", branch="refs/tags/v1", tag="v1"),
    _ctx(pr_number="7"),
    _ctx(ref="refs/pull/7/head", branch="refs/pull/7/head"),
    _ctx(commit="cli-push"),
    _ctx(commit="0" * 40),                                   # the branch was deleted
    _ctx(rule={**RULE, "apply_commit": "PUSHED"}),
    _ctx(rule={**RULE, "apply_commit": "APPLY_COMMIT_PUSHED"}),
], ids=["tag", "pull request", "not a branch", "no commit", "deleted branch", "PUSHED", "PUSHED proto name"])
def test_what_reads_the_commit_it_names(ctx):
    assert not newest_commit.applies(ctx, "webhook", dry_run=False)


def test_a_dry_run_previews_the_commit_it_names():
    assert not newest_commit.applies(_ctx(), "webhook", dry_run=True)


# ── Which commit is applied ──────────────────────────────────────────────────

def test_a_newer_head_is_applied_and_the_pushed_commit_kept():
    ctx = _ctx(A)
    patches, asked = _head(B)
    assert _apply(ctx, patches) == ""
    assert (ctx.commit_sha, ctx.pushed_sha) == (B, A)
    assert asked == [("main", True)]                          # fresh: never a remembered head


def test_a_head_that_is_the_pushed_commit_changes_nothing():
    ctx = _ctx(B)
    patches, _ = _head(B)
    assert _apply(ctx, patches) == "" and (ctx.commit_sha, ctx.pushed_sha) == (B, "")


def test_an_older_head_from_a_lagging_replica_is_not_taken():
    ctx = _ctx(B)
    patches, _ = _head(A)
    assert _apply(ctx, patches) == "" and (ctx.commit_sha, ctx.pushed_sha) == (B, "")


def test_after_a_force_push_the_branchs_commit_is_applied():
    ctx = _ctx(A)
    patches, _ = _head(OTHER)
    assert _apply(ctx, patches) == "" and (ctx.commit_sha, ctx.pushed_sha) == (OTHER, A)


@pytest.mark.parametrize("patches", [
    _head(error=RuntimeError("get_commit_sha failed"))[0],
    _head(B, mirrors=Mirrors(known=(), missing={A}))[0],     # the two cannot be compared
], ids=["no answer", "cannot compare"])
def test_when_the_newest_commit_cannot_be_told_the_pushed_one_is_applied_and_said(patches):
    ctx = _ctx(A)
    note = _apply(ctx, patches)
    assert note.startswith("could not ask for the newest commit of main: ")
    assert note.endswith("; applied the pushed commit")
    assert (ctx.commit_sha, ctx.pushed_sha) == (A, "")


def test_the_message_of_a_newer_commit_comes_from_the_mirror():
    ctx = _ctx(B, pushed_sha=A)
    with patch("app.utils.git.mirror.get_default_mirrors", return_value=Mirrors()):
        assert newest_commit.commit_info(ctx) == ("change b", "Dana")
    assert newest_commit.commit_info(_ctx(A)) is None         # the payload has the pushed commit's own


# ── Nothing left to do ───────────────────────────────────────────────────────

@pytest.fixture
def redis():
    store = FakeRedis()
    with patch("app.pipeline.write_order._client", return_value=store):
        yield store


@pytest.fixture(autouse=True)
def schemas():
    manager = MagicMock()
    manager.schema_commit.return_value = "s1"
    with patch("app.schema_registry.manager.get_schema_manager", return_value=manager):
        yield manager


def _record(env, file="app.yaml", commit=B, rule=RULE):
    from app.pipeline.stage_sync import place_of
    write_order.record_written(datasource="mongo", place=place_of("mongo", rule, "acme", env), repo_url=REPO,
                               file_path=file, commit_sha=commit, env=env,
                               version=write_order.version_of(rule, "s1"))


def _applied(ctx):
    return newest_commit.already_applied(ctx, "mongo", "acme")


def test_a_commit_every_file_already_holds_has_nothing_to_do(redis):
    _record("production")
    assert _applied(_ctx(B, trigger="webhook"))


def test_a_commit_with_no_record_is_synced(redis):
    assert not _applied(_ctx(B, trigger="webhook"))
    _record("production", commit=A)
    assert not _applied(_ctx(B, trigger="webhook"))


def test_one_file_without_a_record_is_enough_to_sync(redis):
    rule = {**RULE, "file_name": "", "file_path_map": {"eu": "eu.yaml", "us": "us.yaml"}, "branch_map": {}}
    _record("eu", file="eu.yaml", rule=rule)
    assert not _applied(_ctx(B, rule=rule, trigger="webhook"))
    _record("us", file="us.yaml", rule=rule)
    assert _applied(_ctx(B, rule=rule, trigger="webhook"))


def test_a_changed_rule_or_schema_is_synced_at_the_same_commit(redis, schemas):
    _record("production")
    assert not _applied(_ctx(B, rule={**RULE, "root_key": "settings"}, trigger="webhook"))
    schemas.schema_commit.return_value = "s2"
    assert not _applied(_ctx(B, trigger="webhook"))


@pytest.mark.parametrize("trigger", ["ui", "self_heal", "cli"])
def test_a_heal_or_a_sync_somebody_starts_writes_again(redis, trigger):
    _record("production")
    assert not _applied(_ctx(B, trigger=trigger))


def test_the_task_of_an_applied_commit_ends_before_the_etl():
    stage_etl = MagicMock(return_value=ETLResult())
    ctx = _ctx(B)
    recorder = MagicMock()
    with (
        patch.object(etl, "run_stage_payload", return_value=ctx),
        patch("app.pipeline.repo_overrides.apply_repo_overrides", side_effect=lambda c, t=None: c),
        patch.object(etl, "run_stage_etl", stage_etl),
        patch.object(newest_commit, "apply_newest", return_value=""),
        patch.object(newest_commit, "already_applied", return_value=True),
        patch.object(etl, "ui_recorder", recorder),
        patch.object(etl.process_webhook_task, "update_state"),
        patch("app.monitoring.tracer.start_webhook_span"),
    ):
        result = etl.process_webhook_task.run(platform="gitea", datasource="mongo", raw_payload="{}", headers={},
                                              received_at=0.0, rule_config={}, tenant_id="acme")
    stage_etl.assert_not_called()
    assert f"nothing to do: {B[:12]} is already applied" in str(result)
    assert recorder.task_finished.call_args.kwargs["message"] == f"nothing to do: {B[:12]} is already applied"

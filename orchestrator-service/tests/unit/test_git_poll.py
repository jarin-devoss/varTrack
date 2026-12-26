"""
tests/unit/test_git_poll.py

The Git poll finds a push whose webhook never arrived (app/pipeline/git_poll.py): which branches it asks about, when
one is behind, which heads it leaves alone (push_attempts), and that one pass runs an interval.
"""
from __future__ import annotations

import json
import threading
import time
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

for _m in ("pymongo", "git", "gitpython"):
    sys.modules.setdefault(_m, MagicMock())

from app.pipeline import git_poll, push_attempts, write_order  # noqa: E402
from app.pipeline import stage_sync  # noqa: E402
from app.ui import ledger  # noqa: E402
from tests.unit._fakes import FakeRedis  # noqa: E402

OLD = "a" * 40
NEW = "b" * 40
NEWER = "c" * 40
REPO = "https://git.example/acme/configs.git"
RULE = {"platform": "gitea", "datasource": "mongo", "tenant_id": "default", "repo_url": REPO,
        "file_name": "app.yaml", "branch_map": {"main": "production"}}


@pytest.fixture
def redis():
    fake = FakeRedis()
    with patch("app.ui.ledger._redis", return_value=fake), \
            patch("app.pipeline.git_credentials.credential_for", return_value=None), \
            patch("app.pipeline.push_attempts.version_of", return_value="v1"):
        yield fake


def _synced(env="production", sha=OLD, repo=REPO, file="app.yaml", rule=RULE, ref="main"):
    """What a sync of *file* at *sha* leaves behind: the ledger's target and the commit written."""
    ledger.record_target(tenant="default", platform=rule["platform"], datasource=rule["datasource"], env=env,
                         repo_url=repo, ref=ref, revision=sha, file_path=file, flat_data={"k": "v"},
                         secret_fields=[], commit_message="", author="", sync={})
    write_order.record_written(datasource=rule["datasource"],
                               place=stage_sync.place_of(rule["datasource"], rule, "default", env),
                               repo_url=repo, file_path=file, commit_sha=sha, env=env)


def _run(rules=(RULE,), heads=None, interval=180.0):
    """One pass against a Git server that answers *heads* ({repository URL: {branch: commit}}). Returns what was
    dispatched as (repository, branch, commit), the summary, and the repositories asked."""
    dispatched, asked = [], []
    answers = heads if heads is not None else {REPO: {"main": NEW}}

    def get_heads(url, *, token=None):
        asked.append(url)
        if url not in answers:
            raise RuntimeError("unreachable")
        return answers[url]

    with patch("app.pipeline.git_extractor.GitExtractor", return_value=SimpleNamespace(get_heads=get_heads)):
        summary = git_poll.run(interval, lambda head, sha: dispatched.append((head.repo_url, head.branch, sha)),
                               rules=list(rules))
    return dispatched, summary, asked


def _attempt(outcome, sha=NEW, version="v1", repo=REPO, branch="main"):
    push_attempts.note(tenant="default", datasource="mongo", repo_url=repo, branch=branch, sha=sha, outcome=outcome,
                       version=version)


# ── Behind, or not ───────────────────────────────────────────────────────────

def test_a_branch_that_moved_is_dispatched_with_its_head(redis):
    _synced()
    dispatched, summary, _ = _run()
    assert dispatched == [(REPO, "main", NEW)]
    assert (summary.repositories, summary.branches, summary.behind, summary.queued) == (1, 1, 1, 1)


def test_a_branch_that_did_not_move_is_left_alone(redis):
    _synced(sha=NEW)
    dispatched, summary, _ = _run()
    assert dispatched == [] and summary.behind == 0


def test_what_was_never_synced_is_left_alone(redis):
    dispatched, summary, asked = _run()
    assert dispatched == [] and asked == [] and summary.branches == 0


def test_a_deleted_branch_is_left_alone(redis):
    _synced()
    dispatched, _, _ = _run(heads={REPO: {"other": NEW}})
    assert dispatched == []


def test_a_repository_that_cannot_be_read_is_counted_and_the_rest_are_polled(redis):
    other = "https://git.example/acme/other.git"
    rule = {**RULE, "datasource": "redis", "repo_url": other}
    _synced()
    _synced(repo=other, rule=rule)
    dispatched, summary, _ = _run(rules=[RULE, rule])
    assert dispatched == [(REPO, "main", NEW)] and summary.errors == 1


def test_one_question_a_repository_however_many_rules_read_it(redis):
    second = {**RULE, "datasource": "redis"}
    _synced()
    _synced(rule=second)
    dispatched, summary, asked = _run(rules=[RULE, second])
    assert asked == [REPO] and len(dispatched) == 2 and summary.repositories == 1


def test_a_suspended_rule_is_not_polled(redis):
    _synced()
    assert _run(rules=[{**RULE, "suspend": True}])[0] == []


# ── Which repositories and branches ──────────────────────────────────────────

def test_a_pattern_rules_repositories_are_the_ones_synced_from(redis):
    rule = {k: v for k, v in RULE.items() if k != "repo_url"} | {"repositories": ["acme/*"]}
    a, b = "https://git.example/acme/a.git", "https://git.example/acme/b.git"
    _synced(repo=a, rule=rule)
    _synced(repo=b, rule=rule)
    dispatched, _, asked = _run(rules=[rule], heads={a: {"main": NEW}, b: {"main": OLD}})
    assert sorted(asked) == [a, b]
    assert dispatched == [(a, "main", NEW)]


def test_a_repository_the_rule_no_longer_covers_is_not_polled(redis):
    rule = {k: v for k, v in RULE.items() if k != "repo_url"} | {
        "repositories": ["acme/*"], "exclude_repositories": ["acme/configs"]}
    _synced(rule=rule)
    assert _run(rules=[rule])[2] == []


def test_branch_as_env_polls_the_branch_of_each_environment_synced(redis):
    rule = {**RULE, "branch_map": {}, "branch_as_env": True}
    _synced(env="qa", rule=rule, ref="qa")
    _synced(env="perf", rule=rule, ref="perf")
    dispatched, _, _ = _run(rules=[rule], heads={REPO: {"qa": NEW, "perf": OLD, "unsynced": NEW}})
    assert dispatched == [(REPO, "qa", NEW)]


@pytest.mark.parametrize("rule,env,ref,expected", [
    ({"branch_map": {"main": "production"}}, "production", "main", ["main"]),
    ({"branch": "trunk", "file_path_map": {"eu": "eu.yaml"}}, "eu", "trunk", ["trunk"]),
    ({"branch_as_env": True}, "qa", "qa", ["qa"]),
    ({"branch_as_env": True, "branch_map": {"qa": "test"}}, "qa", "qa", []),
    ({"branch_map": {"main": "production", "hotfix": "production"}}, "production", "hotfix", ["hotfix"]),
    ({"branch_map": {"main": "production", "hotfix": "production"}}, "production", "v1", []),
    ({}, "production", "main", []),
], ids=["branch_map", "file_path_map", "branch_as_env", "a branch mapped elsewhere",
        "two branches, the one last written", "two branches, neither", "nothing feeds it"])
def test_the_branches_that_feed_an_environment(rule, env, ref, expected):
    assert git_poll.branches_feeding(rule, env, {"ref": ref}) == expected


def test_a_git_sinks_deploy_repository_is_never_polled(redis):
    """What the poll asks about are the repositories a sync read, never the one a git sink writes."""
    rule = {**RULE, "datasource": "git"}
    # where a git sink writes: a deploy repository, which is no source of any rule
    with patch("app.pipeline.stage_sync.place_of", return_value="https://git.example/acme/deploy.git#main"):
        _synced(rule=rule)
        assert _run(rules=[rule])[2] == [REPO]


# ── A head that is not synced again ──────────────────────────────────────────

@pytest.mark.parametrize("outcome,version,again", [
    (push_attempts.DONE, "v1", False),
    (push_attempts.FAILED, "v1", False),
    (push_attempts.FAILED, "the rule before", True),
    (push_attempts.RETRY, "v1", True),
    (push_attempts.QUEUED, "", False),
], ids=["synced", "failed for good", "failed under another rule", "failed for now", "still queued"])
def test_how_the_last_attempt_ended_decides(redis, outcome, version, again):
    _synced()
    _attempt(outcome, version=version)
    assert bool(_run()[0]) is again


def test_a_failed_head_is_counted_as_held_back(redis):
    _synced()
    _attempt(push_attempts.FAILED)
    _, summary, _ = _run()
    assert (summary.behind, summary.queued, summary.held) == (1, 0, 1)


def test_a_new_commit_is_a_new_attempt(redis):
    _synced()
    _attempt(push_attempts.FAILED)
    assert _run(heads={REPO: {"main": NEWER}})[0] == [(REPO, "main", NEWER)]


def test_a_dispatched_head_is_not_dispatched_again_until_it_is_taken_for_lost(redis):
    _synced()
    assert len(_run()[0]) == 1
    assert _run()[0] == []
    record = json.loads(redis.values[f"{push_attempts.PREFIX}default:mongo:acme/configs:main"])
    later = record["at"] + git_poll.QUEUED_FOR_SECONDS + 1
    with patch("app.pipeline.git_poll.time.time", return_value=later):
        assert len(_run()[0]) == 1


# ── What a sync and a webhook record ─────────────────────────────────────────

def _payload(sha=NEW, ref="refs/heads/main"):
    return json.dumps({"ref": ref, "after": sha, "repository": {"clone_url": REPO}})


def _accepted(raw):
    push_attempts.accepted(tenant="default", datasource="mongo", platform="gitea", rule_config=RULE, raw_payload=raw)
    return push_attempts.read(tenant="default", datasource="mongo", repo_url=REPO, branch="main")


def test_an_accepted_webhook_is_recorded_as_queued(redis):
    assert _accepted(_payload())["outcome"] == push_attempts.QUEUED


def test_a_worker_quicker_than_the_request_keeps_what_it_said(redis):
    _attempt(push_attempts.DONE)
    assert _accepted(_payload())["outcome"] == push_attempts.DONE


@pytest.mark.parametrize("raw", [_payload(ref="refs/tags/v1"), _payload(sha="0" * 40), "not json"],
                         ids=["a tag", "a deleted branch", "not a payload"])
def test_what_is_not_a_branch_push_is_not_recorded(redis, raw):
    assert _accepted(raw) is None


@pytest.mark.parametrize("trigger,dry_run,over,recorded", [
    ("webhook", False, {}, True),
    ("git_poll", False, {}, True),
    ("ui", False, {}, False),
    ("self_heal", False, {}, False),
    ("webhook", True, {}, False),
    ("webhook", False, {"tag": "v1"}, False),
    ("webhook", False, {"pr_number": "3"}, False),
])
def test_only_a_branch_push_says_how_it_ended(redis, trigger, dry_run, over, recorded):
    ctx = SimpleNamespace(**{"repo_url": REPO, "ref": "refs/heads/main", "branch": "main", "commit_sha": NEW,
                             "tag": None, "pr_number": None} | over)
    push_attempts.noter(ctx=ctx, trigger=trigger, dry_run=dry_run, tenant="default", datasource="mongo",
                        rule_config=RULE)(push_attempts.DONE)
    assert bool(push_attempts.read(tenant="default", datasource="mongo", repo_url=REPO, branch="main")) is recorded


class ConnectionFailure(Exception):
    """As pymongo names one, which is no built-in ConnectionError."""


class Answered(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def _caused_by(outer, inner):
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize("exc,passing", [
    (ConnectionRefusedError(), True),
    (TimeoutError(), True),
    (ConnectionFailure(), True),
    (Answered(503), True),
    (_caused_by(RuntimeError("write failed"), ConnectionResetError()), True),
    (Answered(422), False),
    (ValueError("the file has secrets in it"), False),
])
def test_which_errors_are_worth_trying_again(exc, passing):
    assert push_attempts.is_passing(exc) is passing


# ── The push it makes ────────────────────────────────────────────────────────

@pytest.mark.parametrize("platform", ["github", "gitea", "gitlab", "bitbucket"])
def test_the_poll_makes_the_push_a_webhook_would_have_sent(platform):
    from app.tasks.payload import extract_branch, extract_commit, extract_repo_url

    payload = json.loads(git_poll.push_payload(REPO, "release/2", NEW))
    assert extract_branch(payload, platform) == "release/2"
    assert extract_commit(payload, platform) == NEW
    assert extract_repo_url(payload) == REPO


def test_a_git_poll_sync_is_named_as_one():
    assert ledger.trigger_from_headers({ledger.TRIGGER_HEADER: "git_poll"}) == "git_poll"


# ── One pass an interval, and saying so ──────────────────────────────────────

def test_one_pass_runs_an_interval_however_many_schedulers_ask(redis):
    from app.tasks import git_poll as task

    with patch("app.pipeline.git_poll.run", return_value=git_poll.Summary()) as run:
        task.git_poll_task(180.0)
        task.git_poll_task(180.0)
    assert run.call_count == 1
    assert json.loads(redis.values[git_poll.STATUS_KEY])["interval"] == 180.0


def test_the_task_dispatches_a_push_marked_as_the_polls():
    from app.tasks import git_poll as task

    head = git_poll.Head("default", "gitea", "mongo", REPO, "main", (), rule=RULE)
    with patch.object(task.process_webhook_task, "apply_async") as apply_async:
        task._dispatch(head, NEW)
    kwargs = apply_async.call_args.kwargs["kwargs"]
    assert kwargs["headers"] == {ledger.TRIGGER_HEADER: "git_poll"}
    assert (kwargs["rule_config"], kwargs["tenant_id"], kwargs["dry_run"]) == (RULE, "default", False)
    assert apply_async.call_args.kwargs["queue"] == "webhooks"


def test_readiness_names_a_poll_that_stopped(redis):
    from app import dependencies

    assert git_poll.overdue() == ""                                   # never ran: nothing to wait for
    git_poll.said_it_ran(180.0)
    assert git_poll.overdue() == ""
    last = json.loads(redis.values[git_poll.STATUS_KEY])["at"]
    assert git_poll.overdue(now=last + 9 * 60 + 1) == "no Git poll for 9 min"
    with patch("app.pipeline.git_poll.time.time", return_value=last + 9 * 60 + 1):
        assert dependencies.readiness()["degraded"]["scheduler"] == "no Git poll for 9 min"
    git_poll.forget_status()
    assert git_poll.overdue(now=last + 9 * 60 + 1) == ""


# ── The scheduler ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,seconds", [("3m", 180), ("10s", 10), ("90", 90), ("1h", 3600), ("0", 0)])
def test_the_interval(text, seconds):
    from app.config import _interval

    assert _interval("GIT_POLL_INTERVAL", text) == seconds


def test_an_interval_that_is_none_is_refused():
    from app.config import _interval

    with pytest.raises(ValueError, match="GIT_POLL_INTERVAL='often'"):
        _interval("GIT_POLL_INTERVAL", "often")


def test_the_scheduler_queues_the_poll_and_nothing_when_it_is_off():
    from app.worker.celery import celery, poll_schedule

    entry = poll_schedule(10)["git-poll"]
    assert entry["kwargs"] == {"interval": 10} and entry["schedule"].total_seconds() == 10
    assert poll_schedule(0) == {}
    assert set(celery.conf.beat_schedule) == {"git-poll"}


def test_a_second_scheduler_is_seen(caplog):
    from app.scheduler.__main__ import heartbeat

    redis = FakeRedis()
    assert heartbeat(redis, "one") == []
    with caplog.at_level("WARNING"):
        assert heartbeat(redis, "two") == ["one"]
    assert "another scheduler is running (one)" in caplog.text


def test_a_stopped_scheduler_takes_its_heartbeat_back(redis):
    from app.scheduler.__main__ import HEARTBEAT_PREFIX, _beat_until

    class StopAfterOneBeat(threading.Event):
        def wait(self, timeout=None):
            assert HEARTBEAT_PREFIX + "one" in redis.values
            self.set()
            return True

    _beat_until(StopAfterOneBeat(), "one")
    assert HEARTBEAT_PREFIX + "one" not in redis.values


# ── A head that waits for another environment (rule.after) ───────────────────────────────────────────────────

def test_a_waiting_head_is_held_for_an_hour_and_then_tried_again():
    record = {"sha": "a" * 40, "outcome": push_attempts.WAITING, "at": 1000.0, "version": ""}
    assert push_attempts.held(record, sha="a" * 40, version="", now=1000.0 + 3599, queued_for=900)
    assert not push_attempts.held(record, sha="a" * 40, version="", now=1000.0 + 3601, queued_for=900)
    assert not push_attempts.held(record, sha="b" * 40, version="", now=1001.0, queued_for=900)    # a new commit


def test_what_waits_is_released_when_the_environment_it_waits_for_syncs():
    redis = FakeRedis()
    for datasource, outcome in (("sql-prod", push_attempts.WAITING), ("sql-other", push_attempts.WAITING),
                                ("sql-done", push_attempts.DONE)):
        push_attempts.note(tenant="acme", datasource=datasource, repo_url="https://git/acme/db", branch="main",
                           sha="a" * 40, outcome=outcome, client=redis)
    assert push_attempts.release(tenant="acme", datasources=["sql-prod", "sql-done"], client=redis) == 1
    def kept(ds):
        return push_attempts.read(tenant="acme", datasource=ds, repo_url="https://git/acme/db", branch="main",
                                  client=redis)["outcome"]
    assert (kept("sql-prod"), kept("sql-other"), kept("sql-done")) == (
        push_attempts.RETRY, push_attempts.WAITING, push_attempts.DONE)
    assert not push_attempts.held(push_attempts.read(tenant="acme", datasource="sql-prod",
                                                     repo_url="https://git/acme/db", branch="main", client=redis),
                                  sha="a" * 40, version="", now=time.time(), queued_for=900)


def test_the_rules_that_wait_for_an_environment_are_the_ones_released(monkeypatch):
    redis = FakeRedis()
    push_attempts.note(tenant="acme", datasource="sql-prod", repo_url="https://git/acme/db", branch="main",
                       sha="a" * 40, outcome=push_attempts.WAITING, client=redis)
    monkeypatch.setattr("app.pipeline.schema_utils.rules_from_bundle_all", lambda tenant: [
        {"datasource": "sql-prod", "after": {"production": "staging"}}, {"datasource": "sql-stage"}])
    assert push_attempts.release_after(tenant="acme", synced={"qa"}, client=redis) == 0
    assert push_attempts.release_after(tenant="acme", synced={"staging"}, client=redis) == 1


def _waiting_head(outcome):
    """An environment that waited for another: its target is in the ledger, and nothing was ever written for it."""
    ledger.record_waiting(tenant="default", platform=RULE["platform"], datasource=RULE["datasource"], env="production",
                          repo_url=REPO, ref="main", revision=NEW, commit_message="", author="",
                          sync={"waiting": "waiting for staging: migration 0001_init is not applied there yet"})
    push_attempts.note(tenant="default", datasource="mongo", repo_url=REPO, branch="main", sha=NEW, outcome=outcome,
                       version="v1")


def test_a_waiting_head_that_was_released_is_synced_at_the_next_pass_though_it_wrote_nothing(redis):
    _waiting_head(push_attempts.WAITING)
    dispatched, _, _ = _run()
    assert dispatched == []                                           # it waits: held
    push_attempts.release(tenant="default", datasources=["mongo"], client=redis)
    dispatched, summary, _ = _run()
    assert dispatched == [(REPO, "main", NEW)] and summary.queued == 1


def test_a_waiting_head_is_tried_again_when_the_hour_is_over(redis):
    _waiting_head(push_attempts.WAITING)
    with patch("time.time", return_value=time.time() + push_attempts.WAITING_FOR_SECONDS + 1):
        dispatched, _, _ = _run()
    assert dispatched == [(REPO, "main", NEW)]


def test_a_head_that_wrote_nothing_and_does_not_wait_is_left_alone(redis):
    _waiting_head(push_attempts.DONE)
    dispatched, _, _ = _run()
    assert dispatched == []


# ── what one pass reads from the ledger ──────────────────────────────────────

def _many_rules(count: int) -> list[dict]:
    return [{**RULE, "datasource": f"ds{i}", "repo_url": f"https://git.example/acme/configs{i % 10}.git"}
            for i in range(count)]


def test_a_pass_reads_the_ledger_once_per_tenant_however_many_rules_and_environments_there_are(redis):
    rules = _many_rules(60)
    for rule in rules:
        _synced(rule=rule, repo=rule["repo_url"])
    with patch.object(redis, "smembers", wraps=redis.smembers) as smembers, \
            patch.object(redis, "mget", wraps=redis.mget) as mget, \
            patch.object(redis, "get", wraps=redis.get) as get:
        heads = git_poll.heads_to_ask(rules)
    assert len(heads) == 60
    assert smembers.call_count == 1 and mget.call_count == 1 and get.call_count == 0


def test_each_tenant_of_a_pass_is_read_once(redis):
    rules = [{**RULE, "tenant_id": "default"}, {**RULE, "datasource": "redis", "tenant_id": "acme"},
             {**RULE, "datasource": "s3", "tenant_id": "acme"}]
    with patch.object(redis, "smembers", wraps=redis.smembers) as smembers:
        git_poll.heads_to_ask(rules)
    assert smembers.call_count == 2          # default and acme, not three rules


def test_the_environments_of_a_rule_are_those_of_its_own_datasource_and_platform(redis):
    other = {**RULE, "datasource": "other"}
    _synced(env="production")
    _synced(env="staging", rule=other)
    heads = git_poll.heads_to_ask([RULE])
    assert [(h.datasource, h.files) for h in heads] == [("mongo", (("production", "app.yaml"),))]


def test_a_repository_a_rule_does_not_cover_is_checked_once_per_rule_not_once_per_environment(redis):
    _synced(env="production")
    _synced(env="staging")
    with patch.object(git_poll, "_covers", wraps=git_poll._covers) as covers:
        git_poll.heads_to_ask([RULE])
    assert covers.call_count == 1

"""
app/pipeline/push_attempts.py
──────────────────────────────
What became of the last sync of each branch push.

The Git poll (git_poll.py) finds a branch whose newest commit is not what a sink holds, and syncs it. Some such
heads must not be synced again: one that is being synced now, one that was synced (a file the commit no longer has
keeps its old record), and one that failed for a reason trying again will not change. So each sync of a branch push
says here which commit it ran and how it ended. A new commit is always a new attempt.

    queued  accepted, or running now
    done    it did all it had to
    failed  the commit is what is wrong: a file that does not parse or fails its schema, a sink that refuses it
    retry   something passing: a source, a secret, a lock or a sink that could not be reached, a slot that never came
    waiting a database environment that waits for another (rule.after): held until that one syncs, or for an hour

A failure is held only under the rule and schemas it happened with: a change to either is a reason to try again.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

PREFIX = "vt:last-attempt:"
TTL_SECONDS = 90 * 24 * 3600

QUEUED, DONE, FAILED, RETRY, WAITING = "queued", "done", "failed", "retry", "waiting"
WAITING_FOR_SECONDS = 3600.0       # a waiting head is tried again after this, whatever released it


# Parts of an exception's class name (its own or a base's) that say the far end was not reached, as the drivers name
# these: pymongo, redis, kazoo, botocore, paramiko, urllib3 and the Git mirror.
_PASSING_NAMES = ("Connection", "Timeout", "Unavailable", "AutoReconnect", "ServerSelection", "Endpoint",
                  "MaxRetry", "SSHException", "MirrorError")


def is_passing(exc: BaseException) -> bool:
    """Whether trying again can get past *exc*: a sink or a server that was not reached, or one that answered with
    "later" (429, 5xx). A refusal is not: the same commit is refused again."""
    seen: BaseException | None = exc
    for _ in range(5):
        if seen is None:
            break
        if isinstance(seen, (ConnectionError, TimeoutError, OSError)) or getattr(seen, "status", None) in (
                429, 500, 502, 503, 504):
            return True
        if any(part in cls.__name__ for cls in type(seen).__mro__ for part in _PASSING_NAMES):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _key(tenant: str, datasource: str, repo_url: str, branch: str) -> str:
    from app.ui import ledger
    return f"{PREFIX}{tenant}:{datasource}:{ledger.repo_name(repo_url)}:{branch}"


def _client() -> Any:
    from app.ui import ledger
    return ledger._redis()


def version_of(rule_config: dict, tenant_id: str) -> str:
    """The rule and the tenant's schemas, as one digest: the same one a written commit is recorded under."""
    from app.pipeline import write_order
    from app.schema_registry.manager import get_schema_manager

    try:
        schemas = get_schema_manager()
        schemas.current_schema_root(tenant_id)
        commit = schemas.schema_commit(tenant_id)
    except Exception:
        commit = ""
    return write_order.version_of(rule_config, commit if isinstance(commit, str) else "")


def note(*, tenant: str, datasource: str, repo_url: str, branch: str, sha: str, outcome: str, version: str = "",
         client: Any = None) -> None:
    """Remember how the sync of *branch* at *sha* stands."""
    try:
        record = {"sha": sha, "outcome": outcome, "at": time.time(), "version": version}
        (client if client is not None else _client()).set(
            _key(tenant, datasource, repo_url, branch), json.dumps(record), ex=TTL_SECONDS)
    except Exception as exc:
        logger.debug("push attempts: %s of %s@%s could not be recorded (%s)", outcome, repo_url, branch, exc)


def read(*, tenant: str, datasource: str, repo_url: str, branch: str, client: Any = None) -> dict | None:
    try:
        raw = (client if client is not None else _client()).get(_key(tenant, datasource, repo_url, branch))
        record = json.loads(raw) if raw else None
    except Exception as exc:
        logger.debug("push attempts: the record of %s@%s could not be read (%s)", repo_url, branch, exc)
        return None
    return record if isinstance(record, dict) else None


def held(record: dict | None, *, sha: str, version: str, now: float, queued_for: float) -> bool:
    """Whether the head *sha* is not to be synced again. A sync queued more than *queued_for* seconds ago is taken
    to be lost."""
    if not record or record.get("sha") != sha:
        return False
    outcome = record.get("outcome")
    if outcome == DONE:
        return True
    if outcome == FAILED:
        return record.get("version", "") == version
    if outcome == QUEUED:
        return now - float(record.get("at", 0)) < queued_for
    if outcome == WAITING:
        return now - float(record.get("at", 0)) < WAITING_FOR_SECONDS
    return False


def due(record: dict | None, *, sha: str, now: float) -> bool:
    """Whether the head *sha*, which waited for another environment, is to be synced now: what it waited for synced
    (the record says RETRY), or it has waited as long as it is held."""
    if not record or record.get("sha") != sha:
        return False
    outcome = record.get("outcome")
    return outcome == RETRY or (outcome == WAITING and now - float(record.get("at", 0)) >= WAITING_FOR_SECONDS)


def release(*, tenant: str, datasources: list[str], client: Any = None) -> int:
    """An environment synced: the heads of these datasources that were waiting are tried again at the next poll pass.
    Returns how many were released."""
    released = 0
    try:
        redis = client if client is not None else _client()
        for datasource in datasources:
            for key in redis.scan_iter(match=f"{PREFIX}{tenant}:{datasource}:*"):
                raw = redis.get(key)
                record = json.loads(raw) if raw else None
                if isinstance(record, dict) and record.get("outcome") == WAITING:
                    redis.set(key, json.dumps({**record, "outcome": RETRY}), ex=TTL_SECONDS)
                    released += 1
    except Exception as exc:
        logger.debug("push attempts: the waiting heads of %s could not be released (%s)", datasources, exc)
    return released


def release_after(*, tenant: str, synced: set[str], client: Any = None) -> int:
    """The environments *synced* are in the databases now: the heads of the rules that wait for one of them (`after`)
    are tried at the next poll pass."""
    if not synced:
        return 0
    try:
        from app.pipeline.rule_layers import rule_name
        from app.pipeline.schema_utils import rules_from_bundle_all
        waiting = sorted({rule_name(r) for r in rules_from_bundle_all(tenant)
                          if synced & {str(v) for v in (r.get("after") or {}).values()}})
    except Exception as exc:
        logger.debug("push attempts: the rules that wait could not be listed (%s)", exc)
        return 0
    return release(tenant=tenant, datasources=waiting, client=client) if waiting else 0


def noter(*, ctx: Any, trigger: str, dry_run: bool, tenant: str, datasource: str,
          rule_config: dict) -> Callable[[str], None]:
    """What a sync calls to say how it stands: it remembers the outcome when the sync is a branch push's, and does
    nothing for a dry run, a tag, a pull request or a sync somebody asked for."""
    from app.pipeline.newest_commit import PUSH_TRIGGERS
    from app.utils.git.mirror import is_commit_sha

    if (dry_run or trigger not in PUSH_TRIGGERS or not ctx.branch or ctx.tag or ctx.pr_number
            or not str(ctx.ref).startswith("refs/heads/") or not is_commit_sha(ctx.commit_sha)):
        return lambda outcome: None

    def say(outcome: str) -> None:
        note(tenant=tenant, datasource=datasource, repo_url=ctx.repo_url, branch=ctx.branch, sha=ctx.commit_sha,
             outcome=outcome, version=version_of(rule_config, tenant) if outcome == FAILED else "")
    return say


def accepted(*, tenant: str, datasource: str, platform: str, rule_config: dict, raw_payload: str,
             client: Any = None) -> None:
    """A webhook's push was queued. Said before a worker has it, so a poll during a backlog does not take the push
    for a lost one. Left alone when the commit is recorded already: a worker can be quicker than the request."""
    from app.tasks.payload import extract_commit, extract_ref, extract_repo_url
    from app.utils.git.mirror import is_commit_sha

    try:
        payload = json.loads(raw_payload)
        ref, sha = extract_ref(payload, platform), extract_commit(payload, platform)
        repo_url = rule_config.get("repo_url") or extract_repo_url(payload)
        if not (ref.startswith("refs/heads/") and is_commit_sha(sha) and repo_url):
            return
        branch = ref.removeprefix("refs/heads/")
        known = read(tenant=tenant, datasource=datasource, repo_url=repo_url, branch=branch, client=client)
        if known and known.get("sha") == sha:
            return
    except Exception as exc:          # never a reason to refuse a webhook
        logger.debug("push attempts: an accepted push could not be recorded (%s)", exc)
        return
    note(tenant=tenant, datasource=datasource, repo_url=repo_url, branch=branch, sha=sha, outcome=QUEUED,
         client=client)

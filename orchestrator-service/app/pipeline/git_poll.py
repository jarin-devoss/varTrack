"""
app/pipeline/git_poll.py
─────────────────────────
Find the pushes whose webhook never arrived.

A webhook can be lost: the Git server gave up, the gateway was down, the message was dropped. Nothing else tells
varTrack that a branch moved, so the sink stays behind until the next push. So every GIT_POLL_INTERVAL one pass asks
each repository for its branch heads and compares them with the commit varTrack last wrote. A branch that moved is
synced as its push would have been.

What one pass compares is what was written before: the repositories and environments the ledger holds. A branch or
environment never synced is left alone; its first sync still needs a push or the UI's Sync.

The scheduler (app/scheduler) only queues the pass. A worker runs it.
"""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from app.pipeline import push_attempts
from app.pipeline.rule_layers import rule_name

logger = logging.getLogger(__name__)

PASS_KEY = "vt:git-poll:pass"          # taken by one pass an interval, however many schedulers ask for one
STATUS_KEY = "vt:git-poll:status"      # when the last pass ran, for readiness
# Passes this many intervals late are named by readiness.
LATE_AFTER = 3
# A sync queued longer ago than this and never finished is taken to be lost, and its head is dispatched again.
QUEUED_FOR_SECONDS = 900.0
_PARALLEL = 8


@dataclass(frozen=True)
class Head:
    """One branch of one repository, as one rule reads it, with the files an earlier sync wrote from it."""
    tenant: str
    platform: str
    datasource: str
    repo_url: str
    branch: str
    files: tuple[tuple[str, str], ...]      # (environment, file)
    rule: dict = field(compare=False, hash=False)


@dataclass
class Summary:
    repositories: int = 0
    branches: int = 0
    behind: int = 0
    queued: int = 0
    held: int = 0           # behind, and not synced: the last attempt at this commit failed for good
    errors: int = 0


def _client() -> Any:
    from app.ui import ledger
    return ledger._redis()


# ── One pass an interval, and saying when it last ran ─────────────────────────

def claim(interval: float, client: Any = None) -> bool:
    """Whether this pass is the interval's one. The lock is a little shorter than the interval, so a scheduler that
    asks a moment early is not put off to the one after."""
    redis = client if client is not None else _client()
    return bool(redis.set(PASS_KEY, str(time.time()), nx=True, ex=max(1, int(interval * 0.8))))


def said_it_ran(interval: float, client: Any = None) -> None:
    try:
        (client if client is not None else _client()).set(
            STATUS_KEY, json.dumps({"at": time.time(), "interval": interval}), ex=max(86400, int(interval * 10)))
    except Exception as exc:
        logger.debug("git poll: the time of the pass could not be recorded (%s)", exc)


def forget_status(client: Any = None) -> None:
    """The poll is off: readiness has nothing to wait for."""
    try:
        (client if client is not None else _client()).delete(STATUS_KEY)
    except Exception as exc:
        logger.debug("git poll: the last pass could not be forgotten (%s)", exc)


def overdue(client: Any = None, now: float | None = None) -> str:
    """What readiness says when the passes have stopped, else ""."""
    try:
        raw = (client if client is not None else _client()).get(STATUS_KEY)
        status = json.loads(raw)
        late = (now if now is not None else time.time()) - float(status["at"])
        if late <= LATE_AFTER * float(status["interval"]):
            return ""
    except Exception:           # never ran, or Redis cannot say: readiness checks Redis itself
        return ""
    return f"no Git poll for {int(late // 60)} min" if late >= 120 else f"no Git poll for {int(late)} s"


# ── What to ask about ─────────────────────────────────────────────────────────

def branches_feeding(rule: dict, env: str, target: dict) -> list[str]:
    """The branches whose newest commit a sync of *env* would read."""
    from app.pipeline.repo_scope import branch_for, own_branch

    branch_map = rule.get("branch_map") or {}
    mapped = sorted(b for b, e in branch_map.items() if e == env)
    own = own_branch(rule) if env in (rule.get("file_path_map") or {}) else ""
    if not mapped and not own:
        branch = branch_for(rule, env)
        # branch_as_env: a branch that branch_map sends elsewhere does not feed the environment of its own name
        return [branch] if branch and branch_map.get(branch, env) == env else []
    if len(mapped) > 1:
        # Two branches write one environment: only the one it was last written from is polled, so the poll never
        # puts one branch's content over the other's.
        mapped = [target["ref"]] if target.get("ref") in mapped else []
    return [*mapped, *([own] if own else [])]


def _repo_url(rule: dict, target: dict, name: str) -> str:
    """The clone URL of the repository the ledger names *name*: the rule's own, else the one of the target's
    server."""
    from app.ui import ledger

    if rule.get("repo_url"):
        return str(rule["repo_url"]) if ledger.repo_name(rule["repo_url"]) == name else ""
    url = str(target.get("repoUrl") or "")
    known = ledger.repo_name(url)
    if not url or not known or known not in url:
        return ""
    head, _, tail = url.rpartition(known)
    return f"{head}{name}{tail}"


def _covers(rule: dict, name: str, tenant: str, skipped: set[str]) -> bool:
    """Whether a push from *name* would still be this rule's and this tenant's, as a webhook's push is checked."""
    from app import tenants
    from app.pipeline.repo_scope import RepositoryNotAllowed, check_repository

    try:
        check_repository(rule, {"repository": {"full_name": name}})
    except RepositoryNotAllowed as exc:
        skipped.add(str(exc))
        return False
    owner = tenants.tenant_of_push(rule, [name])
    if owner != tenant:
        if owner is None:
            skipped.add(f"no declared tenant owns {name}")
        return False
    return True


def heads_to_ask(rules: list[dict]) -> list[Head]:
    """Every branch some rule's environment was written from."""
    from app.ui import ledger

    Key = tuple[str, str, str, str, str]       # Head's first five fields
    wanted: dict[Key, list[tuple[str, str]]] = {}
    rule_of: dict[Key, dict] = {}
    skipped: set[str] = set()
    # What the ledger holds, read once per tenant for the whole pass; and what a rule's repository checks said.
    held: dict[str, dict[str, dict[str, dict]]] = {}
    covered: dict[tuple[str, str, str, str], bool] = {}
    for rule in rules:
        if rule.get("suspend"):
            continue
        tenant = rule.get("tenant_id") or "default"
        platform, datasource = str(rule.get("platform") or ""), rule_name(rule)
        if tenant not in held:
            held[tenant] = ledger.targets_by_datasource(tenant)
        for env, target in sorted(held[tenant].get(datasource, {}).items()):
            if target.get("platform") not in (None, "", platform):
                continue
            files = [(ledger.entry_repo(n, e) or ledger.repo_name(str(target.get("repoUrl") or "")),
                      ledger.entry_file(n, e)) for n, e in ledger.entries_of(target).items()]
            if not files and (target.get("lastSync") or {}).get("waiting"):
                # An environment that waits for another has written nothing, and still has a branch to be synced from.
                files = [(ledger.repo_name(str(target.get("repoUrl") or "")), str(rule.get("file_name") or ""))]
            for name, file_path in files:
                url = _repo_url(rule, target, name)
                if not url or name == "local":
                    continue
                if (ask := (tenant, platform, datasource, name)) not in covered:
                    covered[ask] = _covers(rule, name, tenant, skipped)
                if not covered[ask]:
                    continue
                for branch in branches_feeding(rule, env, target):
                    key = (tenant, platform, datasource, url, branch)
                    wanted.setdefault(key, []).append((env, file_path))
                    rule_of[key] = rule
    for why in sorted(skipped):
        logger.info("git poll: not polled: %s", why)
    return [Head(*key, files=tuple(sorted(set(files))), rule=rule_of[key]) for key, files in wanted.items()]


# ── One pass ──────────────────────────────────────────────────────────────────

def _remote_heads(wanted: list[Head]) -> dict[tuple[str, str | None], dict[str, str] | None]:
    """Every repository's branch heads, asked once for each (repository, credential); None where it could not be."""
    from app.pipeline.git_credentials import credential_for
    from app.pipeline.git_extractor import GitExtractor

    asked = {(head.repo_url, credential_for(head.rule, head.repo_url)) for head in wanted}
    extractor = GitExtractor()

    def ask(item: tuple[str, str | None]) -> tuple[tuple[str, str | None], dict[str, str] | None]:
        url, token = item
        try:
            return item, extractor.get_heads(url, token=token)
        except Exception as exc:
            logger.warning("git poll: the branches of %s cannot be read: %s", url, exc)
            return item, None

    with ThreadPoolExecutor(max_workers=_PARALLEL, thread_name_prefix="git_poll") as pool:
        return dict(pool.map(ask, asked))


def is_behind(head: Head, sha: str, client: Any) -> bool:
    """Whether a file this branch wrote before is at another commit than *sha*."""
    from app.pipeline import write_order
    from app.pipeline.stage_sync import place_of
    from app.utils.git.mirror import is_commit_sha

    for env, file_path in head.files:
        place = place_of(head.datasource, head.rule, head.tenant, env)
        written = write_order.written_commit(datasource=head.datasource, place=place, repo_url=head.repo_url,
                                             file_path=file_path, client=client)
        if is_commit_sha(written) and written != sha:
            return True
    return False


def push_payload(repo_url: str, branch: str, sha: str) -> str:
    """The push the webhook would have sent, as far as a sync reads it."""
    from app.ui import ledger

    return json.dumps({
        "ref": f"refs/heads/{branch}",
        "after": sha,
        "repository": {"full_name": ledger.repo_name(repo_url), "clone_url": repo_url},
        "push": {"changes": [{"new": {"name": branch}}]},       # where Bitbucket's pushes name the branch
        "commits": [],
    })


def run(interval: float, dispatch: Callable[[Head, str], None], client: Any = None,
        rules: list[dict] | None = None) -> Summary:
    """One pass: *dispatch* (the branch, its head) for each branch that moved and was not synced."""
    from app.pipeline.git_credentials import credential_for

    if rules is None:
        from app.pipeline.schema_utils import rules_from_bundle_all
        rules = rules_from_bundle_all(None)
    redis = client if client is not None else _client()
    wanted = heads_to_ask(rules)
    remote = _remote_heads(wanted) if wanted else {}
    summary = Summary(repositories=len(remote), branches=len(wanted),
                      errors=sum(1 for heads in remote.values() if heads is None))
    versions: dict[tuple, str] = {}
    for head in wanted:
        heads = remote.get((head.repo_url, credential_for(head.rule, head.repo_url)))
        sha = (heads or {}).get(head.branch)        # no such branch: deleted, and what it wrote stays
        try:
            if not sha:
                continue
            behind = is_behind(head, sha, redis)
            record = push_attempts.read(tenant=head.tenant, datasource=head.datasource, repo_url=head.repo_url,
                                        branch=head.branch, client=redis)
            # A head that waited for another environment has written nothing, so it is never behind: it is due when
            # what it waited for synced (RETRY), or when the hour it waits at most is over.
            if not behind and not push_attempts.due(record, sha=sha, now=time.time()):
                continue
            key = (head.tenant, head.platform, head.datasource)
            if key not in versions:
                versions[key] = push_attempts.version_of(head.rule, head.tenant)
            if push_attempts.held(record, sha=sha, version=versions[key], now=time.time(),
                                  queued_for=max(QUEUED_FOR_SECONDS, LATE_AFTER * interval)):
                if record and record.get("outcome") in (push_attempts.FAILED, push_attempts.WAITING):
                    summary.behind += 1
                    summary.held += 1
                continue
            summary.behind += 1
            push_attempts.note(tenant=head.tenant, datasource=head.datasource, repo_url=head.repo_url,
                               branch=head.branch, sha=sha, outcome=push_attempts.QUEUED, client=redis)
            dispatch(head, sha)
            summary.queued += 1
            _count(lambda m: m.inc_git_poll_behind(head.datasource))
        except Exception:
            logger.exception("git poll: %s@%s for %s/%s failed", head.repo_url, head.branch, head.platform,
                             head.datasource)
            summary.errors += 1
    return summary


def _count(record: Callable[[Any], None]) -> None:
    try:
        from app.monitoring import get_metrics

        if (metrics := get_metrics()) is not None:
            record(metrics)
    except Exception:
        logger.debug("git poll: a metric could not be counted", exc_info=True)

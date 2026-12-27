"""
app/pipeline/pending_syncs.py
──────────────────────────────
One waiting sync for each rule and branch.

A burst of pushes to one branch asks for the same thing sixty times: put the branch's newest commit where it goes.
A sync applies the newest commit of the branch, whichever commit its push named (newest_commit.py), so the first one
that runs does the work of all the ones queued behind it, and those only find "already applied". Queuing them costs a
queue slot, a worker, a payload read and a lock each, and it is what makes the last commit of a burst wait behind
the first fifty-nine.

So the API queues a sync for a rule and branch only when none is waiting:

    claim    SET vt:pending:<tenant>:<rule>:<repository>:<branch> <task id> NX EX 600
             set      nobody waits: the caller queues the task, with this id
             not set  a sync waits already: nothing is queued, the push's commit is written beside the key, and the
                      waiting task's id is the answer

    take     the task, when it starts, before it asks Git for the newest commit: both keys go, and the commit
             written beside the key is read. A push that arrives while the task runs finds no key and queues one
             task more, which runs after.

Only a push is folded (webhook, git_poll) and only to a branch. A sync somebody asked for, a dry run and a heal never
go through here. Redis not answering is no reason to refuse a push: the sync is queued as it always was.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

logger = logging.getLogger(__name__)

PREFIX = "vt:pending:"
TTL_SECONDS = 600           # a waiting task that never starts (a lost message) does not hold its branch for longer
_TRIES = 3


def _client() -> Any:
    from app.ui import ledger
    return ledger._redis()


def _key(tenant: str, rule: str, repo_url: str, branch: str) -> str:
    from app.ui import ledger
    return f"{PREFIX}{tenant}:{rule}:{ledger.repo_name(repo_url)}:{branch}"


def claim(*, tenant: str, rule: str, repo_url: str, branch: str, sha: str, client: Any = None) -> tuple[str, bool]:
    """(task id, whether the caller queues it). When it does, the task must be queued with that id (apply_async
    task_id=). When not, the id is the one of the sync that waits, and its sha now says the push's commit."""
    task_id = str(uuid.uuid4())
    try:
        redis = client if client is not None else _client()
        key = _key(tenant, rule, repo_url, branch)
        for _ in range(_TRIES):
            if redis.set(key, task_id, nx=True, ex=TTL_SECONDS):
                redis.set(key + ":sha", sha, ex=TTL_SECONDS)
                return task_id, True
            waiting = redis.get(key)
            if not waiting:
                continue                    # it started, or expired, since: take its place
            redis.set(key + ":sha", sha, ex=TTL_SECONDS)
            if redis.get(key) == waiting:   # still waiting after the commit was written: it will read it
                return str(waiting), False
    except Exception as exc:
        logger.warning("pending syncs: %s@%s could not be asked about (%s); queuing the sync", rule, branch, exc)
    return task_id, True                    # not folded: as before, one task for the push (and nothing to release)


def push_of(platform: str, rule_config: dict, raw_payload: str) -> "tuple[str, str, str] | None":
    """(repository, branch, commit) of a push to a branch, which is what is folded; None for anything else: a tag, a
    deleted branch, a payload that is not one."""
    import json

    from app.tasks.payload import extract_commit, extract_ref, extract_repo_url
    from app.utils.git.mirror import is_commit_sha

    try:
        payload = json.loads(raw_payload)
        ref, sha = extract_ref(payload, platform), extract_commit(payload, platform)
        repo_url = rule_config.get("repo_url") or extract_repo_url(payload)
    except Exception:
        return None
    if not (isinstance(ref, str) and ref.startswith("refs/heads/") and repo_url and isinstance(sha, str)
            and is_commit_sha(sha) and set(sha) != {"0"}):
        return None
    return repo_url, ref.removeprefix("refs/heads/"), sha


def queue_push(task: Any, *, kwargs: dict, queue: str, client: Any = None) -> str:
    """Queue *task* (process_webhook_task) for a push, unless a sync of its rule and branch waits already; returns
    the id of the task that will apply it. *kwargs* are the task's own."""
    pushed = push_of(kwargs["platform"], kwargs["rule_config"], kwargs["raw_payload"])
    if pushed is None:
        return task.apply_async(kwargs=kwargs, queue=queue).id
    repo_url, branch, sha = pushed
    where = dict(tenant=kwargs["tenant_id"], rule=kwargs["datasource"], repo_url=repo_url, branch=branch)
    task_id, queues = claim(sha=sha, client=client, **where)
    if not queues:
        logger.info("pending syncs: %s@%s waits already (task %s); %s is left to it",
                    kwargs["datasource"], branch, task_id, sha[:12])
        _count(kwargs["datasource"])
        return task_id
    try:
        return task.apply_async(kwargs=kwargs, queue=queue, task_id=task_id).id
    except Exception:
        release(task_id=task_id, client=client, **where)
        raise


def _count(rule: str) -> None:
    try:
        from app.monitoring import get_metrics

        if (metrics := get_metrics()) is not None:
            metrics.inc_push_folded(rule)
    except Exception:
        logger.debug("pending syncs: a folded push could not be counted", exc_info=True)


def release(*, tenant: str, rule: str, repo_url: str, branch: str, task_id: str, client: Any = None) -> None:
    """The task claimed was not queued: let the next push queue one."""
    try:
        redis = client if client is not None else _client()
        key = _key(tenant, rule, repo_url, branch)
        if redis.get(key) == task_id:
            redis.delete(key)
            redis.delete(key + ":sha")
    except Exception as exc:
        logger.debug("pending syncs: the claim of %s could not be released (%s)", task_id, exc)


def take(*, tenant: str, rule: str, repo_url: str, branch: str, task_id: str, client: Any = None) -> str:
    """The task has started: it no longer waits, and a push from now on queues another. Returns the newest commit
    pushed while it waited ("" when none was, when the key is another task's, or when Redis does not answer). The key
    goes first: a push that finds it gone queues a task of its own, and none writes a commit nobody will read."""
    try:
        redis = client if client is not None else _client()
        key = _key(tenant, rule, repo_url, branch)
        if redis.get(key) != task_id:
            return ""
        redis.delete(key)
        sha = redis.get(key + ":sha") or ""
        redis.delete(key + ":sha")
        return str(sha)
    except Exception as exc:
        logger.debug("pending syncs: the claim of %s could not be taken (%s)", task_id, exc)
        return ""

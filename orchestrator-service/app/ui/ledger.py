"""
app/ui/ledger.py
─────────────────
What the web UI reads back: for every (tenant, datasource, env) the desired
state that was last written from Git, a summary of every task, and a short
event stream. Kept in Redis next to the Celery broker.

Every write here is best-effort — a ledger failure is logged and never
fails a sync.

Keys
────
  vt:ui:target:{tenant}:{datasource}:{env}   JSON  last desired state + last sync
                                             (desiredByFile is keyed "{repo}:{file}": the inventory
                                             prune diffs, and holds only the files the rule reads: a complete
                                             sync lets go a file it no longer reads, whose keys still in the sink
                                             are noted under letGo; pendingPrune holds keys still to delete)
  vt:ui:targets:{tenant}                     SET   "{datasource}|{env}"
  vt:ui:task:{task_id}                       JSON  task summary (7 days)
  vt:ui:tasks:{tenant}                       LIST  task ids, newest first
  vt:ui:events:{tenant}                      LIST  event JSON, newest first
  vt:ui:gen:{tenant}                         HASH  how many times each part ("targets", "tasks", "events") was written;
                                             every write below adds one after it, so a reader that keeps what it read
                                             (app/ui/snapshot.py) knows when it is out of date
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Collection, Iterable

logger = logging.getLogger(__name__)

TASK_TTL_SECONDS = 7 * 24 * 3600
MAX_TASKS = 500
MAX_EVENTS = 1000
SECRET_MASK = "***"

# Celery kills a task after task_time_limit (600 s). A task still recorded as
# running after this long died without recording its end (OOM kill, worker
# restart), and must not keep the watcher waiting for it.
TASK_STALE_AFTER_SECONDS = 15 * 60
ACTIVE_STATES = ("PENDING", "RUNNING", "RETRYING")

# Header carried by tasks that were not started by a Git push.
TRIGGER_HEADER = "x-vartrack-trigger"
# A dry run started only to learn what a sync would delete: it is not listed, and says nothing in the events.
PREVIEW_HEADER = "x-vartrack-preview"

_client = None


def _redis():
    global _client
    if _client is None:
        from app.config import settings
        from app.utils import redis_client
        # short timeouts, and a breaker: a Redis that does not answer costs a call a second at most, then nothing
        _client = redis_client.connect(settings.CELERY_BROKER_URL, master=settings.CELERY_SENTINEL_MASTER,
                                       decode_responses=True)
    return _client


def _key(*parts: str) -> str:
    return "vt:ui:" + ":".join(parts)


def _bump(r, tenant: str, part: str) -> None:
    """Count a write of *part* ("targets", "tasks" or "events") of the tenant's ledger. It comes after the write: a reader
    that sees the new count then finds the new data, and one that read the data first only reads it once more. A count
    that cannot be raised is logged and does not fail the write: the snapshot also drops what it holds after a while."""
    try:
        r.hincrby(_key("gen", tenant), part, 1)
    except Exception:
        logger.warning("ui ledger: the %s generation of %s could not be raised", part, tenant)


def generations(tenant: str) -> dict[str, int]:
    """How many times each part of the tenant's ledger was written: {"targets": n, "tasks": n, "events": n}."""
    held = _redis().hgetall(_key("gen", tenant))
    if not isinstance(held, dict):
        raise TypeError("the ledger's generations were not a hash")
    return {part: int(held.get(part) or 0) for part in ("targets", "tasks", "events")}


def now_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def secret_digest(value: str) -> str:
    """Short digest so secret values can be compared without being stored."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def repo_name(repo_url: str) -> str:
    """'http://gitea:3000/acme/configs.git' → 'acme/configs'."""
    url = (repo_url or "").rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    if "://" in url:
        url = url.split("://", 1)[1]
        url = url.split("/", 1)[1] if "/" in url else url
    if "@" in url and ":" in url.split("@", 1)[1]:  # git@host:owner/repo
        url = url.split(":", 1)[1]
    return url


def inventory_key(repo_url: str, file_path: str) -> str:
    """The key of one file in a target's desiredByFile: its repository and
    path, since two repositories may both feed an environment a file of the
    same name."""
    return f"{repo_name(repo_url)}:{file_path}"


def key_state(desired_value: str, live: Any, digest: str | None = None) -> str:
    """'unreadable' | 'missing' | 'synced' | 'drifted' — one key, as the sink
    holds it (*live*) against what varTrack wrote. A secret is compared by
    *digest*, since its value is not stored. The drift view and prune both
    decide a key's state here."""
    from app.pipeline.sinks.base import Unreadable

    if isinstance(live, Unreadable):
        return "unreadable"  # write-only in the sink: not comparable
    if live is None:
        return "missing"
    same = secret_digest(live) == digest if digest is not None else live == desired_value
    return "synced" if same else "drifted"


def entries_of(target: dict[str, Any] | None) -> dict[str, dict]:
    """A target's desiredByFile entries; a target recorded before per-file
    tracking is one entry."""
    if not target:
        return {}
    by_file = target.get("desiredByFile")
    if by_file is not None:
        return by_file
    if target.get("desired"):
        return {",".join(target.get("files") or []): {
            "desired": target["desired"], "secretDigests": target.get("secretDigests", {})}}
    return {}


def entry_file(name: str, entry: dict) -> str:
    """The path of the file a desiredByFile entry holds; an entry recorded before entries named their file is keyed by it."""
    return str(entry.get("file") or name)


def entry_paths(name: str, entry: dict) -> list[str]:
    """The paths an entry holds: its file; an entry recorded before entries named their file is keyed by the path(s)."""
    if entry.get("file"):
        return [str(entry["file"])]
    return [n for n in name.split(",") if n] or [name]


def entry_repo(name: str, entry: dict) -> str | None:
    """The repository an entry's file was read from (the key is "{repo}:{file}"); None for an entry recorded before the
    key carried the repository."""
    file = entry_file(name, entry)
    suffix = ":" + file
    return name[: -len(suffix)] if name.endswith(suffix) else None


def merge_entries(by_file: dict[str, dict]) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """What a target's per-file entries add up to: (desired, secret digests, the files' paths). A key in two files
    holds whatever was written last."""
    desired: dict[str, str] = {}
    digests: dict[str, str] = {}
    for entry in by_file.values():
        for k, v in entry["desired"].items():
            desired[k] = v
            if k in entry["secretDigests"]:
                digests[k] = entry["secretDigests"][k]
            else:
                digests.pop(k, None)
    names: set[str] = set()
    for name, entry in by_file.items():
        if entry.get("file"):
            names.add(entry["file"])
        else:  # recorded before entries named their file: the key is the path(s)
            names.update(n for n in name.split(",") if n)
    return desired, digests, sorted(names)


def is_active(task: dict[str, Any], now: float | None = None) -> bool:
    """Still running — not finished, and not abandoned by a worker that died."""
    if task.get("state") not in ACTIVE_STATES:
        return False
    try:
        started = datetime.fromisoformat(str(task["createdAt"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return True
    return (now if now is not None else time.time()) - started < TASK_STALE_AFTER_SECONDS


def is_preview(headers: dict[str, str] | None) -> bool:
    return any(k.lower() == PREVIEW_HEADER and v == "1" for k, v in (headers or {}).items())


def trigger_from_headers(headers: dict[str, str] | None, default: str = "webhook") -> str:
    for k, v in (headers or {}).items():
        if k.lower() == TRIGGER_HEADER and v in ("webhook", "git_poll", "cli", "self_heal", "ui"):
            return v
    return default


# ── Writes ────────────────────────────────────────────────────────────────────

def record_target(
    *,
    tenant: str,
    platform: str,
    datasource: str,
    env: str,
    repo_url: str,
    ref: str,
    revision: str,
    file_path: str,
    flat_data: dict[str, Any],
    secret_fields: Iterable[str],
    commit_message: str,
    author: str,
    sync: dict[str, Any],
    pending_prune: Iterable[str] | None = None,
    key_space: str | None = None,
) -> None:
    """Remember the desired state just written for one environment.

    *key_space* is where the sync put its keys (stage_sync.key_space_id; empty
    for a sink that does not delete single keys). It is stored as keySpace so
    a later prune of another target can tell whose keys share its key space;
    None keeps what the target already holds, a target recorded before this
    has no keySpace at all.

    *pending_prune* is the keys the sync wanted to delete and could not (the
    next sync retries them); an empty list clears them, None keeps what the
    target already holds. Each is stored with the value (or secret digest)
    last written, so a retry can tell whether something else changed it."""
    try:
        r = _redis()
        key = _key("target", tenant, datasource, env)
        secrets = set(secret_fields)
        desired = {k: (SECRET_MASK if k in secrets else str(v)) for k, v in flat_data.items()}
        digests = {k: secret_digest(str(v)) for k, v in flat_data.items() if k in secrets}

        # Desired state is kept per file. A sync that wrote only some of the files its rule reads (a file failed, or
        # an environment's other repository fed it) keeps the other entries; a complete one lets go the files the rule
        # no longer reads (see let_go, called by the recorder).
        prev_raw = r.get(key)
        prev = json.loads(prev_raw) if prev_raw else {}
        by_file = dict(entries_of(prev))
        entry_key = inventory_key(repo_url, file_path)
        # Entries recorded before the key carried the repository: this file's.
        by_file.pop(file_path, None)
        by_file.pop(entry_key, None)
        by_file[entry_key] = {"file": file_path, "desired": desired, "secretDigests": digests}  # last written last

        desired, digests, files = merge_entries(by_file)
        prev_pending: dict[str, dict] = prev.get("pendingPrune") or {}
        wanted = prev_pending if pending_prune is None else pending_prune
        pending = {}
        for k in sorted(set(wanted)):
            if k in desired:
                continue  # written again: no longer stale
            if k in prev_pending:
                pending[k] = prev_pending[k]
            elif k in (prev.get("desired") or {}):
                pending[k] = {"value": prev["desired"][k], "digest": (prev.get("secretDigests") or {}).get(k)}

        doc = {
            "tenant": tenant,
            "platform": platform,
            "datasource": datasource,
            "env": env,
            "repository": repo_name(repo_url),
            "repoUrl": repo_url,
            "ref": ref,
            "revision": revision,
            "commitMessage": commit_message,
            "author": author,
            "files": files,
            "desired": desired,
            "secretDigests": digests,
            "desiredByFile": by_file,
            "pendingPrune": pending,
            "lastSync": sync,
        }
        # A file written again is read again, and a key in the desired state is no longer one that was left behind.
        left = _still_left(prev.get("letGo"), desired, written=entry_key)
        if left:
            doc["letGo"] = left
        space = key_space if key_space is not None else prev.get("keySpace")
        if space is not None:
            doc["keySpace"] = space
        r.set(key, json.dumps(doc))
        r.sadd(_key("targets", tenant), f"{datasource}|{env}")
        _bump(r, tenant, "targets")
    except Exception:
        logger.warning("ui ledger: record_target failed", exc_info=True)


def record_waiting(*, tenant: str, platform: str, datasource: str, env: str, repo_url: str, ref: str, revision: str,
                   commit_message: str, author: str, sync: dict[str, Any]) -> None:
    """An environment that waits for another (rule.after) has written nothing: its sync, with what it waits for, is
    attached to its target, which is made, with no desired state, when the environment has never been written."""
    try:
        r = _redis()
        key = _key("target", tenant, datasource, env)
        raw = r.get(key)
        if raw:
            doc = json.loads(raw)
            doc["lastSync"] = sync
        else:
            doc = {"tenant": tenant, "platform": platform, "datasource": datasource, "env": env,
                   "repository": repo_name(repo_url), "repoUrl": repo_url, "ref": ref, "revision": revision,
                   "commitMessage": commit_message, "author": author, "files": [], "desired": {},
                   "secretDigests": {}, "desiredByFile": {}, "pendingPrune": {}, "lastSync": sync}
            r.sadd(_key("targets", tenant), f"{datasource}|{env}")
        r.set(key, json.dumps(doc))
        _bump(r, tenant, "targets")
    except Exception:
        logger.warning("ui ledger: record_waiting failed", exc_info=True)


def _still_left(let_go: dict[str, dict] | None, desired: dict[str, str], *, written: str = "") -> dict[str, dict]:
    """A target's letGo without the entry written again (*written*) and without the keys now desired."""
    out: dict[str, dict] = {}
    for name, held in (let_go or {}).items():
        if name == written:
            continue
        keys = {k: v for k, v in (held.get("keys") or {}).items() if k not in desired}
        if keys:
            out[name] = {**held, "keys": keys}
    return out


def let_go(*, tenant: str, datasource: str, env: str, entries: dict[str, Iterable[str]], task_id: str) -> None:
    """The rule no longer reads these files for *env*: take their entries (*entries*: the ledger's key of each, with
    the keys of it that are still in the sink) out of the desired state. Those keys stay noted under letGo, with the
    value (or secret digest) written, so the environment can show what was left behind: they are no longer desired,
    and are never counted as drift. Best-effort, like every write here."""
    try:
        r = _redis()
        key = _key("target", tenant, datasource, env)
        raw = r.get(key)
        if not raw:
            return
        doc = json.loads(raw)
        by_file = dict(entries_of(doc))
        let_go_notes = dict(doc.get("letGo") or {})
        for name, left in entries.items():
            entry = by_file.pop(name, None)
            if entry is None:
                continue
            kept = {k for k in left if k in entry["desired"]}
            if kept:
                let_go_notes[name] = {
                    "file": entry_file(name, entry), "taskId": task_id, "at": now_iso(),
                    "keys": {k: {"value": entry["desired"][k], "digest": entry["secretDigests"].get(k)} for k in sorted(kept)},
                }
            else:
                let_go_notes.pop(name, None)
        desired, digests, files = merge_entries(by_file)
        doc.update({"desiredByFile": by_file, "desired": desired, "secretDigests": digests, "files": files})
        left_over = _still_left(let_go_notes, desired)
        if left_over:
            doc["letGo"] = left_over
        else:
            doc.pop("letGo", None)
        r.set(key, json.dumps(doc))
        _bump(r, tenant, "targets")
    except Exception:
        logger.warning("ui ledger: let_go failed", exc_info=True)


def settle_let_go(*, tenant: str, datasource: str, env: str, gone: Collection[str]) -> None:
    """Keys noted under letGo that the sink no longer holds (pruned since, or deleted by hand) are noted no more."""
    try:
        r = _redis()
        key = _key("target", tenant, datasource, env)
        raw = r.get(key)
        if not raw:
            return
        doc = json.loads(raw)
        held = doc.get("letGo") or {}
        gone = set(gone)
        left = {}
        for name, note in held.items():
            keys = {k: v for k, v in note["keys"].items() if k not in gone}
            if keys:
                left[name] = {**note, "keys": keys}
        if left == held:
            return
        if left:
            doc["letGo"] = left
        else:
            doc.pop("letGo", None)
        r.set(key, json.dumps(doc))
        _bump(r, tenant, "targets")
    except Exception:
        logger.warning("ui ledger: settle_let_go failed", exc_info=True)


def update_target_sync(*, tenant: str, datasource: str, env: str, sync: dict[str, Any]) -> None:
    """Attach a sync result (e.g. a failure) to an environment without changing its desired state."""
    try:
        r = _redis()
        key = _key("target", tenant, datasource, env)
        raw = r.get(key)
        if not raw:
            return
        doc = json.loads(raw)
        doc["lastSync"] = sync
        r.set(key, json.dumps(doc))
        _bump(r, tenant, "targets")
    except Exception:
        logger.warning("ui ledger: update_target_sync failed", exc_info=True)


def record_task(task: dict[str, Any], *, tenant: str, new: bool = False) -> None:
    """Store a task summary in the shape the UI reads (camelCase)."""
    try:
        r = _redis()
        r.set(_key("task", task["taskId"]), json.dumps({**task, "tenant": tenant}), ex=TASK_TTL_SECONDS)
        if new:
            lst = _key("tasks", tenant)
            # A retried task starts again under the same id: list it once.
            r.lrem(lst, 0, task["taskId"])
            r.lpush(lst, task["taskId"])
            r.ltrim(lst, 0, MAX_TASKS - 1)
        _bump(r, tenant, "tasks")
    except Exception:
        logger.warning("ui ledger: record_task failed", exc_info=True)


def record_task_if_absent(task: dict[str, Any], *, tenant: str, listed: bool = True) -> bool:
    """List a task a worker has not started yet, unless the worker already recorded it (it was quicker than
    the request that queued it). Returns whether this call recorded it."""
    try:
        r = _redis()
        if not r.set(_key("task", task["taskId"]), json.dumps({**task, "tenant": tenant}), ex=TASK_TTL_SECONDS, nx=True):
            return False
        if listed:
            lst = _key("tasks", tenant)
            r.lrem(lst, 0, task["taskId"])
            r.lpush(lst, task["taskId"])
            r.ltrim(lst, 0, MAX_TASKS - 1)
        _bump(r, tenant, "tasks")
        return True
    except Exception:
        logger.warning("ui ledger: record_task_if_absent failed", exc_info=True)
        return False


def record_event(
    *,
    tenant: str,
    reason: str,
    message: str,
    warning: bool = False,
    rule: str | None = None,
    env: str | None = None,
    task_id: str | None = None,
) -> None:
    try:
        r = _redis()
        event = {
            "id": uuid.uuid4().hex,
            "time": now_iso(),
            "type": "Warning" if warning else "Normal",
            "reason": reason,
            "message": message,
            **({"rule": rule} if rule else {}),
            **({"env": env} if env else {}),
            **({"taskId": task_id} if task_id else {}),
        }
        lst = _key("events", tenant)
        r.lpush(lst, json.dumps(event))
        r.ltrim(lst, 0, MAX_EVENTS - 1)
        _bump(r, tenant, "events")
    except Exception:
        logger.warning("ui ledger: record_event failed", exc_info=True)


# ── Reads ─────────────────────────────────────────────────────────────────────

def list_targets(tenant: str) -> list[dict[str, Any]]:
    r = _redis()
    members = sorted(r.smembers(_key("targets", tenant)))
    if not members:
        return []
    keys = [_key("target", tenant, *m.split("|", 1)) for m in members]
    return [json.loads(raw) for raw in r.mget(keys) if raw]


def targets_by_datasource(tenant: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Every target of a tenant, as {datasource: {env: target}}: one SMEMBERS and one MGET however many there are. What a
    caller that walks all the rules wants, instead of list_envs and get_target once per rule and environment."""
    r = _redis()
    parts = [m.split("|", 1) for m in sorted(r.smembers(_key("targets", tenant)))]
    found: dict[str, dict[str, dict[str, Any]]] = {}
    if not parts:
        return found
    for (datasource, env), raw in zip(parts, r.mget([_key("target", tenant, *p) for p in parts])):
        if raw:
            found.setdefault(datasource, {})[env] = json.loads(raw)
    return found


def list_envs(tenant: str, datasource: str) -> list[str]:
    """The environments a datasource has been synced to."""
    members = _redis().smembers(_key("targets", tenant))
    return sorted(m.split("|", 1)[1] for m in members if m.split("|", 1)[0] == datasource)


def forget_target(tenant: str, datasource: str, env: str) -> bool:
    """Drop what the ledger holds for one environment of a datasource: its desired state, last sync and drift mark.
    Its events and the tasks that wrote it stay in their lists. False when it held nothing."""
    try:
        r = _redis()
        removed = r.delete(_key("target", tenant, datasource, env))
        r.srem(_key("targets", tenant), f"{datasource}|{env}")
        r.delete(f"vt:ui:drift:{tenant}:{datasource}:{env}")
        _bump(r, tenant, "targets")
        return bool(removed)
    except Exception:
        logger.warning("ui ledger: forget_target failed", exc_info=True)
        return False


def get_target(tenant: str, datasource: str, env: str) -> dict[str, Any] | None:
    raw = _redis().get(_key("target", tenant, datasource, env))
    return json.loads(raw) if raw else None


def get_task(task_id: str) -> dict[str, Any] | None:
    raw = _redis().get(_key("task", task_id))
    return json.loads(raw) if raw else None


def rule_of(record: dict[str, Any]) -> str:
    """The rule a task or event belongs to, as "platform/datasource". One recorded
    before it named its platform is "/datasource"."""
    return record.get("rule") or "/" + str(record.get("datasource") or "")


def page_tasks(tenant: str, *, rule: str | None = None, rules: Collection[str] | None = None,
               trigger: str | None = None, limit: int = 100, offset: int = 0) -> tuple[list[dict[str, Any]], int | None]:
    """One page of a tenant's tasks, newest first, and where the next one starts
    (None at the end). Tasks outside *rules* (every rule when None; none when empty)
    are skipped inside the scan, before they count toward *limit*, so a page of
    ``limit`` holds ``limit`` tasks the caller may see whenever that many exist."""
    r = _redis()
    ids = r.lrange(_key("tasks", tenant), 0, MAX_TASKS - 1)
    tasks: list[dict[str, Any]] = []
    pos = max(0, offset)
    while pos < len(ids):
        batch = ids[pos:pos + 100]
        for n, raw in enumerate(r.mget([_key("task", i) for i in batch])):
            if not raw:
                continue
            task = json.loads(raw)
            if rule and task.get("rule") != rule:
                continue
            if rules is not None and rule_of(task) not in rules:
                continue
            if trigger and task.get("trigger") != trigger:
                continue
            tasks.append(task)
            if len(tasks) >= limit:
                following = pos + n + 1
                return tasks, (following if following < len(ids) else None)
        pos += len(batch)
    return tasks, None


def list_tasks(tenant: str, *, rule: str | None = None, rules: Collection[str] | None = None,
               limit: int = 100) -> list[dict[str, Any]]:
    return page_tasks(tenant, rule=rule, rules=rules, limit=limit)[0]


def list_events(tenant: str, *, rule: str | None = None, rules: Collection[str] | None = None,
                limit: int = 200) -> list[dict[str, Any]]:
    """Newest first; events outside *rules* (every rule when None) are skipped before *limit*."""
    events = [json.loads(raw) for raw in _redis().lrange(_key("events", tenant), 0, MAX_EVENTS - 1)]
    if rule:
        events = [e for e in events if e.get("rule") == rule]
    if rules is not None:
        events = [e for e in events if e.get("rule") in rules]
    return events[:limit]

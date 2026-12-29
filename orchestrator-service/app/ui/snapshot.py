"""
app/ui/snapshot.py
───────────────────
What the web UI's reads see of the ledger, kept in the API process and read again only when a write changed it.

Every write to a tenant's ledger raises a count in Redis (ledger.generations: one for the targets, one for the tasks, one
for the events). A read asks for the counts, one HGETALL, and answers from what it holds when they are the ones it read
the data at; otherwise it reads that part again. A page that took one SMEMBERS, one MGET and a walk over 500 tasks per
request takes one HGETALL until something is written.

  targets   read whole again (SMEMBERS and one MGET), as the ledger holds them.
  tasks     the ids again (one LRANGE) and only the tasks that are new or not finished: a finished task does not change.
  events    the head of the list: an event is never changed, so the ones in front of the held first one are the new ones.

What is held is read-only: a caller that changes a record changes it for every request.

Redis that does not answer: the read answers from what it holds, and says since when (stale), so the page stays up for a
while without it. A process that holds nothing yet raises, as the ledger's own read would. The count of a write that could
not be raised (ledger._bump logs it) does not hold an answer for more than MAX_AGE_SECONDS. Where the counts cannot be read
and nothing is held, nothing is kept either, and every read goes to Redis as it did before.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Collection

from app.ui import ledger

logger = logging.getLogger(__name__)

# What is held is read again after this long whatever the counts say.
MAX_AGE_SECONDS = 30.0
# How many events at the head of the list a refresh looks at before it reads the whole list.
_EVENT_HEAD = 50

_PARTS = ("targets", "tasks", "events")


class _Part:
    __slots__ = ("value", "generation", "read_at")

    def __init__(self) -> None:
        self.value: Any = None
        self.generation = -1
        self.read_at = 0.0


class _Held:
    """What one process holds of one tenant's ledger in one Redis."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.parts = {name: _Part() for name in _PARTS}
        self.stale_since: float | None = None


_held: dict[tuple[int, str], _Held] = {}
_guard = threading.Lock()


def _slot(client: Any, tenant: str) -> _Held:
    key = (id(client), tenant)
    with _guard:
        slot = _held.get(key)
        if slot is None:
            slot = _held[key] = _Held()
        return slot


def forget() -> None:
    """Drop everything held (a test, or a process that was told its Redis changed)."""
    with _guard:
        _held.clear()


def stale_since(tenant: str) -> str | None:
    """When the answers of this process for *tenant* stopped being checked against Redis (it did not answer), None while
    they are."""
    since = _slot(ledger._redis(), tenant).stale_since
    return ledger.now_iso(since) if since is not None else None


def _current(tenant: str, name: str, read) -> Any:
    """The held value of a part, read again with *read(previous value)* when its count moved or it is old."""
    client = ledger._redis()
    slot = _slot(client, tenant)
    part = slot.parts[name]
    now = time.monotonic()
    try:
        generation = ledger.generations(tenant)[name]
    except Exception:
        if part.value is None:
            return read(None)         # nothing held and no count: the ledger's own read, which raises if Redis is down
        slot.stale_since = slot.stale_since or time.time()
        return part.value
    slot.stale_since = None
    if part.value is not None and part.generation == generation and now - part.read_at < MAX_AGE_SECONDS:
        return part.value
    with slot.lock:
        # Another request may have read it while this one waited.
        if part.value is not None and part.generation == generation and now - part.read_at < MAX_AGE_SECONDS:
            return part.value
        try:
            value = read(part.value)
        except Exception:
            if part.value is None:
                raise
            logger.warning("ui snapshot: %s of %s could not be read again; answering from what is held", name, tenant,
                           exc_info=True)
            slot.stale_since = slot.stale_since or time.time()
            return part.value
        # The count was read before the data: if a write came between, the data is newer than the count, and the next
        # request reads once more.
        part.value, part.generation, part.read_at = value, generation, time.monotonic()
        return value


# ── Targets ───────────────────────────────────────────────────────────────────

def list_targets(tenant: str) -> list[dict[str, Any]]:
    """ledger.list_targets, from the snapshot. Do not change the records."""
    return list(_current(tenant, "targets", lambda _previous: ledger.list_targets(tenant)))


def get_target(tenant: str, datasource: str, env: str) -> dict[str, Any] | None:
    """One target, from the snapshot of the tenant's targets (ledger.get_target reads Redis for it). Do not change it."""
    for record in _current(tenant, "targets", lambda _previous: ledger.list_targets(tenant)):
        if record.get("datasource") == datasource and record.get("env") == env:
            return record
    return None


# ── Tasks ─────────────────────────────────────────────────────────────────────

def _read_tasks(tenant: str, previous: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    r = ledger._redis()
    ids = r.lrange(ledger._key("tasks", tenant), 0, ledger.MAX_TASKS - 1)
    held = {task["taskId"]: task for task in previous or [] if task.get("taskId")}
    # A finished task is not written again, except by a retry, which lists it again at the head: so the tasks in front of
    # the first one held, that one, the new ones and the unfinished ones are read.
    before = list(held)
    ahead = ids.index(before[0]) if before and before[0] in ids else len(ids)
    wanted = [i for n, i in enumerate(ids) if n <= ahead or i not in held or held[i].get("state") in ledger.ACTIVE_STATES]
    wanted_set = set(wanted)
    fresh: dict[str, dict[str, Any]] = {}
    for start in range(0, len(wanted), 200):
        batch = wanted[start:start + 200]
        for task_id, raw in zip(batch, r.mget([ledger._key("task", i) for i in batch])):
            if raw:
                fresh[task_id] = json.loads(raw)
    out = []
    for task_id in ids:
        task = fresh.get(task_id) if task_id in wanted_set else held.get(task_id)
        if task is not None:                     # a task whose record expired is no longer listed
            out.append(task)
    return out


def list_tasks(tenant: str, *, rule: str | None = None, rules: Collection[str] | None = None,
               limit: int = 100) -> list[dict[str, Any]]:
    """ledger.list_tasks, from the snapshot: newest first, those outside *rules* skipped before *limit*."""
    found: list[dict[str, Any]] = []
    for task in _current(tenant, "tasks", lambda previous: _read_tasks(tenant, previous)):
        if rule and task.get("rule") != rule:
            continue
        if rules is not None and ledger.rule_of(task) not in rules:
            continue
        found.append(task)
        if len(found) >= limit:
            break
    return found


# ── Events ────────────────────────────────────────────────────────────────────

def _read_events(tenant: str, previous: list[tuple[str, dict[str, Any]]] | None) -> list[tuple[str, dict[str, Any]]]:
    """The events as (raw JSON, parsed), newest first."""
    r = ledger._redis()
    key = ledger._key("events", tenant)
    if previous:
        head = r.lrange(key, 0, _EVENT_HEAD - 1)
        first = previous[0][0]
        if first in head:
            new = head[:head.index(first)]
            return ([(raw, json.loads(raw)) for raw in new] + previous)[:ledger.MAX_EVENTS]
    return [(raw, json.loads(raw)) for raw in r.lrange(key, 0, ledger.MAX_EVENTS - 1)]


def list_events(tenant: str, *, rule: str | None = None, rules: Collection[str] | None = None,
                limit: int = 200) -> list[dict[str, Any]]:
    """ledger.list_events, from the snapshot."""
    events = [event for _raw, event in _current(tenant, "events", lambda previous: _read_events(tenant, previous))]
    if rule:
        events = [e for e in events if e.get("rule") == rule]
    if rules is not None:
        events = [e for e in events if e.get("rule") in rules]
    return events[:limit]

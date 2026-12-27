"""
e2e/sentinel/failover.py

The orchestrator's Redis clients through a Sentinel failover (docker compose --profile sentinel).

The ledger, the sync lock and the Celery broker are reached through a Sentinel (sentinel:// URL, master "vartrack").
The master is then shut down, as a crashed Redis is; the Sentinels promote the replica; and the same clients, with no
restart, write the ledger, take a lock and queue a task on the new master.

    docker compose --profile sentinel run --rm sentinel-failover
"""
from __future__ import annotations

import socket
import sys
import time
import uuid

import redis

SENTINELS = [("sentinel-1", 26379), ("sentinel-2", 26379), ("sentinel-3", 26379)]
MASTER = "vartrack"
DEADLINE_SECONDS = 60


def say(ok: bool, what: str, detail: str = "") -> bool:
    print(f"  {'OK  ' if ok else 'FAIL'} {what}{(' - ' + detail) if detail else ''}", flush=True)
    return ok


def master_address() -> tuple[str, int]:
    for host, port in SENTINELS:
        try:
            found = redis.Redis(host=host, port=port, socket_timeout=2, decode_responses=True).execute_command(
                "SENTINEL", "get-master-addr-by-name", MASTER)
            if found:
                return found[0], int(found[1])
        except redis.RedisError:
            continue
    raise RuntimeError("no Sentinel names a master")


def work_with_redis(tag: str) -> list[tuple[bool, str]]:
    """What a sync does with Redis: a ledger write, a sync lock, a task queued."""
    from app.ui import ledger
    from app.worker.celery import celery

    outcomes: list[tuple[bool, str]] = []
    try:
        ledger.record_event(tenant="sentinel-test", reason="SyncSucceeded", message=f"event {tag}")
        events = ledger._redis().lrange(ledger._key("events", "sentinel-test"), 0, 0)
        outcomes.append((bool(events) and tag in events[0], f"ledger write and read ({tag})"))
    except Exception as exc:
        outcomes.append((False, f"ledger write and read ({tag}): {exc!r}"))
    try:
        lock = ledger._redis().lock(f"vt:sync-lock:sentinel-test:{tag}", timeout=30, blocking_timeout=5)
        outcomes.append((lock.acquire(), f"sync lock taken ({tag})"))
        lock.release()
    except Exception as exc:
        outcomes.append((False, f"sync lock ({tag}): {exc!r}"))
    try:
        result = celery.send_task("app.tasks.etl.refresh_schema_task", kwargs={"platform": "gitea", "repo": "x/y",
                                  "branch": "main", "raw_payload": "{}", "headers": {}, "tenant_id": "sentinel-test"},
                                  queue="schema", task_id=str(uuid.uuid4()))
        outcomes.append((bool(result.id), f"task queued on the broker ({tag})"))
    except Exception as exc:
        outcomes.append((False, f"task queued ({tag}): {exc!r}"))
    return outcomes


def main() -> int:
    failed = 0
    before = master_address()
    print(f"master before: {before[0]}:{before[1]}", flush=True)
    for ok, what in work_with_redis("before"):
        failed += not say(ok, what)

    # The replica has what was written before the master goes (as a crash after the write would leave it).
    direct = redis.Redis(host=before[0], port=before[1], socket_timeout=5)
    replicas = direct.wait(1, 2000)
    failed += not say(replicas >= 1, "the replica has the writes", f"{replicas} replica(s)")
    started = time.monotonic()
    with socket.create_connection(before, timeout=5) as conn:    # the master dies: no answer comes back, no retry
        conn.sendall(b"SHUTDOWN NOSAVE\r\n")
    print(f"master shut down ({time.monotonic() - started:.1f} s to ask)", flush=True)

    # The same clients, in the same process, with no restart: the first calls fail, and then they do not.
    after = None
    seen = "nothing"
    while time.monotonic() - started < DEADLINE_SECONDS:
        try:
            now = master_address()
            seen = f"{now[0]}:{now[1]}"
            if now != before:
                after = now
                break
        except Exception as exc:
            seen = repr(exc)
        time.sleep(1)
    failed += not say(after is not None, "a Sentinel names a new master",
                      f"after {time.monotonic() - started:.1f} s; the last answer was {seen}")
    if after is None:
        return 1
    print(f"master after: {after[0]}:{after[1]}", flush=True)

    recovered = False
    while time.monotonic() - started < DEADLINE_SECONDS:
        outcomes = work_with_redis("after")
        if all(ok for ok, _ in outcomes):
            recovered = True
            for ok, what in outcomes:
                say(ok, what)
            break
        time.sleep(1)
    failed += not say(recovered, "the ledger, the lock and the broker work on the new master",
                      f"{time.monotonic() - started:.1f} s after the master went")
    print("RESULT:", "PASS" if not failed else f"FAIL ({failed})", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

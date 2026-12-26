#!/usr/bin/env python3
"""
How long from a commit to the config being live, and where does the time go?

A load script for this machine, not one of the regression suites and not run by CI. The e2e stack must be up
(`docker compose up -d` in e2e/, with the regression done). Run it from anywhere:

    python e2e/load/commit_to_live.py                         # 1 commit a second for 60 s
    python e2e/load/commit_to_live.py --rate 0.5 --seconds 120
    python e2e/load/commit_to_live.py --rules mongo,redis-hash

It commits a new value of `cache.ttl_seconds` to the config repository at a fixed rate (open model: a slow system
does not slow the commits down), waits for the queue to drain, and then for each commit reports the time until every
rule that reads the file had finished its sync. Every task also says how long it waited (waited.queue, waited.lock,
waited.slot, read from the ledger the web UI reads), so the time that is not a sync's own work has a name:

  * queue  how long the task sat on the queue before a worker started it;
  * lock   how long it waited for the sync lock of the place it writes;
  * slot   how long it waited for a slot of a sync limit.

The script reads the tasks from the ledger in Redis (`docker exec`), so it needs no sign-in to the web UI.
Everything runs on this machine, in Docker Desktop: the numbers say how a change compares with another, not what a
production host will do.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import time
from datetime import datetime

import requests

GITEA = "http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs"
ADMIN = ("demo-admin", "VarTrack123")
FILE = "app-settings.yaml"
REDIS = "e2e-redis-1"
TENANT = "default"


def quantile(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    k = (len(ordered) - 1) * p
    low = int(k)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (k - low)


def redis_cli(*args: str) -> list[str]:
    out = subprocess.run(["docker", "exec", REDIS, "redis-cli", *args],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if out.returncode != 0:
        raise SystemExit(f"redis-cli {' '.join(args)}: {out.stderr.strip() or out.stdout.strip()}")
    return out.stdout.splitlines()


def ledger_tasks() -> list[dict]:
    """The tasks the web UI lists, newest first (up to 500: ledger.MAX_TASKS)."""
    ids = redis_cli("LRANGE", f"vt:ui:tasks:{TENANT}", "0", "499")
    tasks: list[dict] = []
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        # Not a terminal, so redis-cli prints each value as it is: a JSON document on one line, an empty line for a missing key.
        lines = redis_cli("MGET", *[f"vt:ui:task:{i}" for i in batch])
        tasks += [json.loads(line) for line in lines if line.startswith("{")]
    return tasks


def when(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rate", type=float, default=1.0, help="commits a second")
    ap.add_argument("--seconds", type=int, default=60, help="how long to commit")
    ap.add_argument("--rules", default="mongo,mongo-file,redis-hash", help="the rules that read the file, by name")
    ap.add_argument("--drain", type=int, default=45, help="seconds to wait for the queue to drain after the last commit")
    ap.add_argument("--name", default="run", help="a label for the commit messages and the report")
    args = ap.parse_args()
    rules = [r for r in args.rules.split(",") if r]

    got = requests.get(f"{GITEA}/contents/{FILE}", auth=ADMIN, timeout=15)
    got.raise_for_status()
    body, sha = base64.b64decode(got.json()["content"]).decode(), got.json()["sha"]

    sent: list[tuple[str, float, float]] = []      # (commit sha, send time, how long Gitea took)
    refused = 0
    count = int(args.rate * args.seconds)
    t0 = time.time()
    for i in range(count):
        due = t0 + i / args.rate
        if due > time.time():
            time.sleep(due - time.time())
        text = re.sub(r'ttl_seconds: "\d+"', f'ttl_seconds: "{1000 + i}"', body)
        sent_at = time.time()
        r = requests.put(f"{GITEA}/contents/{FILE}", auth=ADMIN, timeout=30, json={
            "content": base64.b64encode(text.encode()).decode(), "sha": sha, "message": f"load {args.name} {i}"})
        took = (time.time() - sent_at) * 1000
        if r.status_code in (200, 201):
            sha = r.json()["content"]["sha"]
            sent.append((r.json()["commit"]["sha"], sent_at, took))
            body = text
        else:
            refused += 1
    print(f"## {args.name}: {len(sent)} commits sent at {args.rate}/s over {args.seconds}s ({refused} refused by Gitea); "
          f"Gitea commit p50 {quantile([s[2] for s in sent], .5):.0f} ms, p95 {quantile([s[2] for s in sent], .95):.0f} ms")

    time.sleep(args.drain)
    by: dict[tuple[str, str], dict] = {}
    for task in ledger_tasks():
        name = (task.get("rule") or "").split("/", 1)[-1]
        if name in rules and task.get("revision"):
            by.setdefault((task["revision"], name), task)

    latencies: list[float] = []
    missing = failed = 0
    waits: dict[str, list[float]] = {"queue": [], "lock": [], "slot": []}
    for revision, sent_at, _ in sent:
        done = []
        for name in rules:
            task = by.get((revision, name))
            if task is None:
                missing += 1          # a newer commit may have been applied instead of this one
                continue
            if task["state"] != "SUCCEEDED":
                failed += 1
            if task.get("finishedAt"):
                done.append(when(task["finishedAt"]) - sent_at)
            for kind in waits:
                if kind in (task.get("waited") or {}):
                    waits[kind].append(float(task["waited"][kind]))
        if done:
            latencies.append(max(done))

    def line(label: str, values: list[float]) -> str:
        if not values:
            return f"   {label:30} no data"
        return (f"   {label:30} p50 {quantile(values, .5):6.2f}  p95 {quantile(values, .95):6.2f}  "
                f"p99 {quantile(values, .99):6.2f}  max {max(values):6.2f}  (n={len(values)})")

    print(f"   commits with every rule synced: {len(latencies)}/{len(sent)}; rule-syncs missing {missing} "
          f"(a later commit may have been applied instead), not SUCCEEDED {failed}")
    print(line("commit -> last rule done, s", latencies))
    for kind, label in (("queue", "waited on the queue, s"), ("lock", "waited for a lock, s"), ("slot", "waited for a slot, s")):
        print(line(label, waits[kind]))


if __name__ == "__main__":
    sys.exit(main())

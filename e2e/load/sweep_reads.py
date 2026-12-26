#!/usr/bin/env python3
"""
How fast does the orchestrator's API answer the web UI's reads, and what does it do when asked for more than it can?

A load script for this machine, not one of the regression suites and not run by CI. The e2e stack must be up
(`docker compose up -d` in e2e/, with the regression done, so there are rules and environments to read), and the web UI's
sign-in off, as the stack has it. Run it from anywhere:

    python e2e/load/sweep_reads.py                                  # 25, 50, 100, 200, 400 requests a second, 20 s each
    python e2e/load/sweep_reads.py --rates 100,200 --seconds 10
    python e2e/load/sweep_reads.py --base http://localhost:8000 --tenant default

For each rate it sends the reads at that rate, whatever the answers are (an open load: a slow answer does not slow the
next request), a list of the rules, the page of one rule and the list of tasks in turn, and reports per rate:

  * the answers by status (200, 503 refused for want of room, anything else, no answer);
  * the time of the answers that were 200: median, p95, p99 and the slowest;
  * the time of a 503, which must be a few milliseconds: a request is refused, not queued.

The targets of the API on four cores: p95 at most 200 ms at 200 requests a second from one process and at 400 from four
(api.processes), p95 at most 50 ms at 100, and a refusal within 50 ms.

Everything runs on this machine: the numbers say how the settings compare, not what a production host will do.
"""
from __future__ import annotations

import argparse
import http.client
import json
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit


def quantile(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    k = (len(ordered) - 1) * p
    low = int(k)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (k - low)


class Reader:
    """One connection per thread: the API's keep-alive is part of what a browser does."""

    def __init__(self, base: str, tenant: str) -> None:
        parts = urlsplit(base)
        self.host, self.port = parts.hostname or "localhost", parts.port or 80
        self.tenant = tenant
        self.local = threading.local()

    def get(self, path: str, timeout: float = 15.0) -> tuple[int, float, bytes]:
        started = time.perf_counter()
        for attempt in (0, 1):
            conn = getattr(self.local, "conn", None)
            if conn is None:
                conn = self.local.conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
            try:
                conn.request("GET", path, headers={"Accept": "application/json", "X-Tenant-ID": self.tenant})
                response = conn.getresponse()
                body = response.read()
                return response.status, time.perf_counter() - started, body
            except (OSError, http.client.HTTPException):
                conn.close()
                self.local.conn = None
                if attempt:
                    return 0, time.perf_counter() - started, b""
        return 0, time.perf_counter() - started, b""


def first_rule(reader: Reader) -> str | None:
    status, _, body = reader.get("/v1/ui/rules")
    if status != 200:
        return None
    for rule in json.loads(body).get("rules") or []:
        if rule.get("name") and not rule.get("refused"):
            return str(rule["name"])          # "platform/datasource", as the page's address has it
    return None


def sweep(reader: Reader, rate: float, seconds: float, paths: list[str]) -> dict:
    results: list[tuple[int, float]] = []
    lock = threading.Lock()

    def one(path: str) -> None:
        status, took, _ = reader.get(path)
        with lock:
            results.append((status, took))

    count = int(rate * seconds)
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max(32, int(rate))) as pool:
        for n in range(count):
            due = started + n / rate
            pause = due - time.perf_counter()
            if pause > 0:
                time.sleep(pause)
            pool.submit(one, paths[n % len(paths)])
    wall = time.perf_counter() - started
    ok = [took for status, took in results if status == 200]
    refused = [took for status, took in results if status == 503]
    other = sorted({status for status, _ in results if status not in (200, 503)})
    return {
        "rate": rate, "sent": count, "wall": wall, "ok": len(ok), "refused": len(refused),
        "other": {str(s): sum(1 for status, _ in results if status == s) for s in other},
        "ok_ms": [1000 * t for t in ok], "refused_ms": [1000 * t for t in refused],
    }


def show(row: dict) -> None:
    ok, refused = row["ok_ms"], row["refused_ms"]
    print(f"{row['rate']:>6.0f}/s  sent {row['sent']:>6}  200: {row['ok']:>6}  503: {row['refused']:>6}  other: {row['other'] or '-'}")
    if ok:
        print(f"           200 in ms: median {statistics.median(ok):7.1f}  p95 {quantile(ok, .95):7.1f}  "
              f"p99 {quantile(ok, .99):7.1f}  max {max(ok):7.1f}")
    if refused:
        print(f"           503 in ms: median {statistics.median(refused):7.1f}  p95 {quantile(refused, .95):7.1f}  "
              f"max {max(refused):7.1f}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://localhost:8000", help="the orchestrator API")
    parser.add_argument("--tenant", default="default")
    parser.add_argument("--rates", default="25,50,100,200,400", help="requests a second, comma separated")
    parser.add_argument("--seconds", type=float, default=20.0, help="how long each rate lasts")
    args = parser.parse_args()

    reader = Reader(args.base, args.tenant)
    rule = first_rule(reader)
    paths = ["/v1/ui/rules", "/v1/ui/tasks?limit=50"]
    if rule:
        paths.insert(1, f"/v1/ui/rules/{rule}")
    else:
        print("no rule to read the page of: only the lists are asked for")
    print(f"reading {args.base}: {', '.join(paths)}")
    for _ in range(5):                                     # a first read of every page, so the first rate is not the cold one
        for path in paths:
            reader.get(path)
    for rate in [float(r) for r in args.rates.split(",") if r.strip()]:
        show(sweep(reader, rate, args.seconds, paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

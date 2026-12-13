"""
app/scheduler/__main__.py
──────────────────────────
Start the scheduler:

    python -m app.scheduler

One per deployment. It runs Celery beat, which queues the Git poll every GIT_POLL_INTERVAL (default 3m, 0 is off)
for a worker to run. It reads the broker's address as the worker does (CONFIG_PATH, CELERY_BROKER_URL) and needs
nothing else: it calls no API and opens no port.

It is not part of the worker, because workers are scaled and each would schedule its own passes. Two schedulers do
no harm, since one pass runs an interval however many ask, but each says in its log that it sees the other.
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import tempfile
import threading
import time
import uuid
from typing import Any

logger = logging.getLogger("app.scheduler")

HEARTBEAT_PREFIX = "vt:scheduler:"
HEARTBEAT_EVERY = 30
HEARTBEAT_TTL = 90


def heartbeat(client: Any, me: str) -> list[str]:
    """Say this scheduler is running; returns the others that are."""
    client.set(HEARTBEAT_PREFIX + me, str(time.time()), ex=HEARTBEAT_TTL)
    others = sorted(key.removeprefix(HEARTBEAT_PREFIX)
                    for key in client.scan_iter(match=HEARTBEAT_PREFIX + "*")
                    if key.removeprefix(HEARTBEAT_PREFIX) != me)
    if others:
        logger.warning("another scheduler is running (%s): one is enough, and one Git poll still runs an interval",
                       ", ".join(others))
    return others


def _beat_until(stopped: threading.Event, me: str) -> None:
    """Heartbeat until *stopped*, then take it back, so the scheduler that replaces this one does not see it."""
    from app.ui import ledger

    while not stopped.is_set():
        try:
            heartbeat(ledger._redis(), me)
        except Exception as exc:
            logger.debug("the heartbeat could not be written (%s)", exc)
        stopped.wait(HEARTBEAT_EVERY)
    try:
        ledger._redis().delete(HEARTBEAT_PREFIX + me)
    except Exception as exc:
        logger.debug("the heartbeat could not be removed (%s)", exc)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s: %(levelname)s/scheduler] %(message)s")

    from app.config import settings
    from app.pipeline import git_poll
    from app.worker.celery import celery

    interval = settings.GIT_POLL_INTERVAL_SECONDS
    if interval:
        logger.info("the Git poll runs every %g s", interval)
    else:
        logger.info("GIT_POLL_INTERVAL=0: the Git poll is off")
        git_poll.forget_status()

    me = f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
    stopped = threading.Event()
    beating = threading.Thread(target=_beat_until, args=(stopped, me), name="heartbeat", daemon=True)
    beating.start()
    try:
        # The schedule file holds when each entry last ran, nothing that matters if it is lost.
        celery.Beat(schedule=os.path.join(tempfile.gettempdir(), "vartrack-beat"), loglevel="INFO").run()
    finally:        # beat returns on SIGTERM
        stopped.set()
        beating.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())

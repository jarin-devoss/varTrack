"""
app/api/leader.py
──────────────────
Which of the API's processes does what only one may do: serve the gRPC port, run the admin server (health and metrics)
and the schema refresh, and read every sink once at start.

With one process, which is the default, that process is the leader and nothing is locked. With more, `python -m app.api`
(app/api/__main__.py) names a lock file in the environment; the first process to lock it is the leader and the others
serve HTTP only. The lock goes with its process, so when the leader stops the next process that starts takes its place.
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

LOCK_ENV = "VARTRACK_API_LEADER_LOCK"

_held = None            # the open lock file: closed only when the process ends
_leader: bool | None = None


def lock_path(port: int) -> str:
    return str(Path(tempfile.gettempdir()) / f"vartrack-api-{port}.leader")


def _try_lock(handle) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def claim() -> bool:
    """Whether this process is the leader. Decided once, by the first call."""
    global _held, _leader
    if _leader is not None:
        return _leader
    path = os.environ.get(LOCK_ENV, "")
    if not path:
        _leader = True
        return True
    handle = open(path, "a+")
    if _try_lock(handle):
        _held, _leader = handle, True
    else:
        handle.close()
        _leader = False
    logger.info("api process %d is %s", os.getpid(), "the leader: it serves gRPC and the admin port" if _leader else "a follower: HTTP only")
    return _leader


def is_leader() -> bool:
    return claim()


def forget() -> None:
    """Let go of the lock and the decision (a test)."""
    global _held, _leader
    if _held is not None:
        _held.close()
    _held, _leader = None, None

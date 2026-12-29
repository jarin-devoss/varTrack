"""
app/utils/redis_client.py
──────────────────────────
How the orchestrator's own Redis clients (the ledger, the locks, the sessions, the caches) are made.

A URL is a Redis, or a Redis Sentinel:

    redis://[:password@]host:port/db
    sentinel://[:password@]host1:26379;sentinel://host2:26379;sentinel://host3:26379/db     (+ the master's name)

With Sentinel the client asks the Sentinels who the master is, and asks again when a connection to it fails, so a
failover costs the calls in flight and not a restart. The password is the master's: the Sentinels are asked without
one. Celery reads the same URL and the master's name (worker/celery.py): the broker follows a failover too.

Every client made here also stops asking a Redis that does not answer. Without that, a read that makes eight calls
to a Redis that hangs waits eight timeouts; with it the third failure opens a breaker, and for the next few seconds
a call fails at once. The callers that can answer without Redis (the UI's held snapshot) do; the others fail as
they did, only sooner.
"""
from __future__ import annotations

import functools
import logging
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)

SENTINEL_SCHEME = "sentinel://"

CONNECT_TIMEOUT_SECONDS = 0.5
SOCKET_TIMEOUT_SECONDS = 1.0
BREAKER_FAILURES = 3
BREAKER_PAUSE_SECONDS = 5.0


class Breaker:
    """Stops the calls to a Redis that does not answer: BREAKER_FAILURES in a row open it for BREAKER_PAUSE_SECONDS.
    After that one call is let through, and one more failure opens it again."""

    def __init__(self, failures: int = BREAKER_FAILURES, pause: float = BREAKER_PAUSE_SECONDS, clock=time.monotonic):
        self._failures, self._pause, self._clock = failures, pause, clock
        self._count = 0
        self._open_until = 0.0
        self._lock = threading.Lock()

    def before(self) -> None:
        if self.is_open():
            from redis.exceptions import ConnectionError as RedisConnectionError
            raise RedisConnectionError(f"redis is not answering; it is not asked again for {self._pause:.0f} s")

    def is_open(self) -> bool:
        return self._clock() < self._open_until

    def failed(self) -> None:
        with self._lock:
            self._count += 1
            if self._count >= self._failures:
                if self._clock() >= self._open_until:
                    logger.warning("redis does not answer (%d calls failed): not asked again for %.0f s",
                                   self._count, self._pause)
                self._open_until = self._clock() + self._pause

    def succeeded(self) -> None:
        with self._lock:
            self._count = 0
            self._open_until = 0.0


BREAKER = Breaker()


def is_unreachable(exc: BaseException) -> bool:
    """Whether *exc* is Redis not answering (a refused or lost connection, a timeout) and not a command it refused."""
    try:
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError
    except ImportError:  # no redis library: only the built-in network errors can be it
        return isinstance(exc, (ConnectionError, TimeoutError))
    return isinstance(exc, (RedisConnectionError, RedisTimeoutError, ConnectionError, TimeoutError))


@functools.lru_cache(maxsize=1)
def guarded_class() -> Any:
    """GuardedRedis: a Redis client that goes through BREAKER. Made on first use, so that importing this module
    does not import redis."""
    import redis
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    class _GuardedPipeline(redis.client.Pipeline):
        def execute(self, raise_on_error: bool = True):
            BREAKER.before()
            try:
                result = super().execute(raise_on_error)
            except (RedisConnectionError, RedisTimeoutError):
                BREAKER.failed()
                raise
            BREAKER.succeeded()
            return result

    class GuardedRedis(redis.Redis):
        def execute_command(self, *args: Any, **options: Any) -> Any:
            BREAKER.before()
            try:
                result = super().execute_command(*args, **options)
            except (RedisConnectionError, RedisTimeoutError):
                BREAKER.failed()
                raise
            BREAKER.succeeded()
            return result

        def pipeline(self, transaction: bool = True, shard_hint: Any = None) -> _GuardedPipeline:
            return _GuardedPipeline(self.connection_pool, self.response_callbacks, transaction, shard_hint)

    return GuardedRedis


def is_sentinel_url(url: str) -> bool:
    return url.startswith(SENTINEL_SCHEME)


def parse_sentinel_url(url: str) -> tuple[list[tuple[str, int]], str | None, str | None, int | None]:
    """(sentinels, username, password, db) of ``sentinel://[:pw@]h1:p1;sentinel://h2:p2/db``. The password, the user
    and the database are the first address's that names one."""
    hosts: list[tuple[str, int]] = []
    username = password = None
    db: int | None = None
    for part in url.split(";"):
        part = part.strip()
        if not part:
            continue
        parsed = urlsplit(part if "://" in part else SENTINEL_SCHEME + part)
        if not parsed.hostname:
            raise ValueError(f"not a Sentinel address: {part!r}")
        hosts.append((parsed.hostname, parsed.port or 26379))
        username = username or (unquote(parsed.username) if parsed.username else None)
        password = password or (unquote(parsed.password) if parsed.password else None)
        path = parsed.path.strip("/")
        if db is None and path:
            db = int(path)
    if not hosts:
        raise ValueError("a Sentinel URL names no Sentinel")
    return hosts, username, password, db


def connect(url: str, *, master: str | None = None, db: int | None = None,
            connect_timeout: float = CONNECT_TIMEOUT_SECONDS, timeout: float = SOCKET_TIMEOUT_SECONDS,
            **options: Any) -> Any:
    """A client for *url*: the Redis it names, or the master of the Sentinels it names (*master* is its name)."""
    timeouts = {"socket_connect_timeout": connect_timeout, "socket_timeout": timeout}
    if not is_sentinel_url(url):
        if db is not None:
            options["db"] = db
        return guarded_class().from_url(url, **timeouts, **options)
    if not master:
        raise ValueError("a Sentinel URL needs the name of the master (CELERY_SENTINEL_MASTER, or sentinel_master of "
                         "the Redis datasource)")
    sentinels, username, password, url_db = parse_sentinel_url(url)
    from redis.sentinel import Sentinel

    sentinel = Sentinel(sentinels, sentinel_kwargs=dict(timeouts), **timeouts)
    return sentinel.master_for(
        master, redis_class=guarded_class(), db=db if db is not None else (url_db or 0),
        username=username, password=password, **options)

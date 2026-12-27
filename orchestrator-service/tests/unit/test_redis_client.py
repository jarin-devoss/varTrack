"""
tests/unit/test_redis_client.py

The orchestrator's Redis clients (app/utils/redis_client.py): Sentinel URLs, short timeouts, and a breaker that stops
asking a Redis that does not answer.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.utils import redis_client
from app.utils.redis_client import Breaker

# tests/conftest.py stands a mock in for redis; these tests are about the real client, so they take it back for their
# own run (and put the mock back after).


def _redis_modules():
    return [name for name in sys.modules if name == "redis" or name.startswith("redis.")]


@pytest.fixture(autouse=True)
def real():
    saved = {name: sys.modules.pop(name) for name in _redis_modules()}
    redis_client.guarded_class.cache_clear()
    import redis
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import ResponseError
    try:
        yield SimpleNamespace(redis=redis, ConnectionError=RedisConnectionError, ResponseError=ResponseError,
                              Guarded=redis_client.guarded_class())
    finally:
        for name in _redis_modules():
            del sys.modules[name]
        sys.modules.update(saved)
        redis_client.guarded_class.cache_clear()


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


# ── Sentinel URLs ────────────────────────────────────────────────────────────

def test_a_sentinel_url_names_every_sentinel_the_password_and_the_database():
    url = "sentinel://:s3cret@s1:26379;sentinel://s2:26380;sentinel://s3/2"
    assert redis_client.parse_sentinel_url(url) == ([("s1", 26379), ("s2", 26380), ("s3", 26379)], None, "s3cret", 2)


def test_a_sentinel_url_without_a_sentinel_is_refused():
    with pytest.raises(ValueError):
        redis_client.parse_sentinel_url("sentinel://")


def test_a_sentinel_needs_the_masters_name():
    with pytest.raises(ValueError, match="master"):
        redis_client.connect("sentinel://s1:26379;sentinel://s2:26379")


def test_a_sentinel_client_is_the_master_the_sentinels_name_and_has_the_short_timeouts(real):
    seen = {}

    class _Sentinel:
        def __init__(self, sentinels, sentinel_kwargs=None, **options):
            seen.update(sentinels=sentinels, sentinel_kwargs=sentinel_kwargs, options=options)

        def master_for(self, name, **options):
            seen.update(master=name, master_options=options)
            return "client"

    with patch("redis.sentinel.Sentinel", _Sentinel):
        client = redis_client.connect("sentinel://:pw@s1:26379;sentinel://s2:26379/1", master="vartrack",
                                      decode_responses=True)

    assert client == "client"
    assert seen["sentinels"] == [("s1", 26379), ("s2", 26379)] and seen["master"] == "vartrack"
    assert seen["options"] == {"socket_connect_timeout": 0.5, "socket_timeout": 1.0}
    assert seen["sentinel_kwargs"] == {"socket_connect_timeout": 0.5, "socket_timeout": 1.0}   # asked without the password
    assert seen["master_options"]["password"] == "pw" and seen["master_options"]["db"] == 1
    assert seen["master_options"]["redis_class"] is real.Guarded and seen["master_options"]["decode_responses"]


def test_a_plain_url_is_a_client_with_the_short_timeouts(real):
    client = redis_client.connect("redis://redis:6379/3", decode_responses=True)
    options = client.connection_pool.connection_kwargs
    assert isinstance(client, real.Guarded)
    assert (options["host"], options["db"]) == ("redis", 3)
    assert (options["socket_connect_timeout"], options["socket_timeout"]) == (0.5, 1.0)


# ── The breaker ──────────────────────────────────────────────────────────────

def test_three_failures_open_the_breaker_for_five_seconds_and_one_more_opens_it_again(real):
    clock = Clock()
    breaker = Breaker(clock=clock)
    for _ in range(2):
        breaker.failed()
    breaker.before()                                           # two failures: still asked

    breaker.failed()
    with pytest.raises(real.ConnectionError, match="not answering"):
        breaker.before()

    clock.now += 5.1                                           # the pause is over: one call is let through
    breaker.before()
    breaker.failed()                                           # and it fails: the pause starts again
    with pytest.raises(real.ConnectionError):
        breaker.before()

    clock.now += 5.1
    breaker.before()
    breaker.succeeded()                                        # it answered: counting starts again
    breaker.failed()
    breaker.before()


def test_a_client_stops_asking_a_redis_that_does_not_answer(real):
    redis_client.BREAKER.succeeded()
    asked = []

    def refuse(self, *args, **options):
        asked.append(args)
        raise real.ConnectionError("connection refused")

    client = real.Guarded(host="127.0.0.1", port=1)
    try:
        with patch.object(real.redis.Redis, "execute_command", refuse):
            for _ in range(10):
                with pytest.raises(real.ConnectionError):
                    client.get("k")
        assert len(asked) == 3                                  # the other seven did not leave the process
    finally:
        redis_client.BREAKER.succeeded()


def test_an_answer_that_is_an_error_does_not_count_against_redis(real):
    redis_client.BREAKER.succeeded()

    def refuse(self, *args, **options):
        raise real.ResponseError("WRONGTYPE")

    client = real.Guarded(host="127.0.0.1", port=1)
    try:
        with patch.object(real.redis.Redis, "execute_command", refuse):
            for _ in range(10):
                with pytest.raises(real.ResponseError):
                    client.get("k")
        assert not redis_client.BREAKER.is_open()
    finally:
        redis_client.BREAKER.succeeded()


def test_a_pipeline_goes_through_the_breaker_too(real):
    redis_client.BREAKER.succeeded()
    asked = []

    def refuse(self, raise_on_error=True):
        asked.append(1)
        raise real.ConnectionError("connection refused")

    client = real.Guarded(host="127.0.0.1", port=1)
    try:
        with patch.object(real.redis.client.Pipeline, "execute", refuse):
            for _ in range(6):
                pipe = client.pipeline()
                pipe.get("k")
                with pytest.raises(real.ConnectionError):
                    pipe.execute()
        assert len(asked) == 3 and redis_client.BREAKER.is_open()
    finally:
        redis_client.BREAKER.succeeded()


# ── What names a Sentinel in config.cue ──────────────────────────────────────

def test_a_redis_datasource_in_sentinel_mode_makes_the_broker_a_sentinel_url():
    from app.config import _bundle_overrides

    bundle = {
        "celeryBrokerDatasource": "redis-broker",
        "datasources": [{"redis": {"tag": "broker", "mode": "SENTINEL", "hosts": ["s1:26379", "s2:26379", "s3:26379"],
                                   "sentinelMaster": "vartrack", "database": 0}}],
    }
    overrides = _bundle_overrides(bundle)
    assert overrides["CELERY_BROKER_URL"] == "sentinel://s1:26379;sentinel://s2:26379;sentinel://s3:26379/0"
    assert overrides["CELERY_SENTINEL_MASTER"] == "vartrack"


def test_a_standalone_redis_datasource_is_the_url_it_always_was():
    from app.config import _bundle_overrides

    bundle = {"celeryBrokerDatasource": "redis-broker",
              "datasources": [{"redis": {"tag": "broker", "mode": "STANDALONE", "hosts": ["redis:6379"]}}]}
    overrides = _bundle_overrides(bundle)
    assert overrides["CELERY_BROKER_URL"] == "redis://redis:6379/0"
    assert "CELERY_SENTINEL_MASTER" not in overrides

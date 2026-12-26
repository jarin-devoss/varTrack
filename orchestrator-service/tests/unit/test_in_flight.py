"""
tests/unit/test_in_flight.py

A process that already answers api.max_in_flight requests refuses the next at once, with 503 and Retry-After
(app/api/middlewares/in_flight.py); the health checks and the metrics are never refused.
"""
from __future__ import annotations

import asyncio

import pytest

from app.api.middlewares.in_flight import InFlightMiddleware


class Held:
    """An app whose requests wait until a test lets them go."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.started = 0

    async def __call__(self, scope, receive, send):
        self.started += 1
        await self.gate.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _call(app, path="/v1/ui/rules"):
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    await app({"type": "http", "path": path}, receive, send)
    start = sent[0]
    return start["status"], dict(start["headers"])


def _run(coro):
    return asyncio.run(coro)


def test_the_request_past_the_limit_is_refused_at_once_with_retry_after():
    async def scenario():
        inner = Held()
        app = InFlightMiddleware(inner, limit=2)
        first, second = asyncio.ensure_future(_call(app)), asyncio.ensure_future(_call(app))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert app.in_flight == 2
        status, headers = await _call(app)
        assert status == 503 and headers[b"retry-after"] == b"1"
        assert inner.started == 2                    # the refused one never reached the app
        inner.gate.set()
        assert (await first)[0] == 200 and (await second)[0] == 200
        assert app.in_flight == 0
        inner.gate.clear()
        later = asyncio.ensure_future(_call(app))
        await asyncio.sleep(0)
        assert app.in_flight == 1                    # room again once the others finished
        inner.gate.set()
        await later

    _run(scenario())


@pytest.mark.parametrize("path", ["/v1/health", "/v1/health/readiness", "/health/live", "/metrics"])
def test_the_probes_and_the_scrape_are_never_refused(path):
    async def scenario():
        inner = Held()
        app = InFlightMiddleware(inner, limit=1)
        busy = asyncio.ensure_future(_call(app))
        await asyncio.sleep(0)
        probe = asyncio.ensure_future(_call(app, path))
        await asyncio.sleep(0)
        inner.gate.set()
        assert (await probe)[0] == 200 and (await busy)[0] == 200

    _run(scenario())


def test_a_request_that_fails_still_gives_back_its_place():
    async def scenario():
        async def broken(scope, receive, send):
            raise RuntimeError("boom")

        app = InFlightMiddleware(broken, limit=1)
        with pytest.raises(RuntimeError):
            await _call(app)
        assert app.in_flight == 0

    _run(scenario())


def test_only_http_is_counted():
    async def scenario():
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["type"])

        app = InFlightMiddleware(inner, limit=1)
        await app({"type": "lifespan"}, None, None)
        assert seen == ["lifespan"] and app.in_flight == 0

    _run(scenario())


def test_a_refusal_is_counted_in_the_metrics(monkeypatch):
    from app.monitoring import metrics as metrics_module

    counted = []

    class Metrics:
        def inc_api_refused(self):
            counted.append(1)

    monkeypatch.setattr("app.monitoring.get_metrics", lambda: Metrics())

    async def scenario():
        inner = Held()
        app = InFlightMiddleware(inner, limit=1)
        busy = asyncio.ensure_future(_call(app))
        await asyncio.sleep(0)
        assert (await _call(app))[0] == 503
        inner.gate.set()
        await busy

    _run(scenario())
    assert counted == [1]
    assert metrics_module.OrchestratorMetrics is not None


def test_the_counter_exists_and_is_named_as_documented():
    from app.monitoring.metrics import OrchestratorMetrics

    metrics = OrchestratorMetrics()
    metrics.inc_api_refused()
    names = {sample.name for family in metrics._registry.collect() for sample in family.samples}
    assert "vartrack_api_refused_total" in names

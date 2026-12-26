"""
app/api/middlewares/in_flight.py
─────────────────────────────────
Refuses a request at once, with 503 and "Retry-After: 1", when this process is already answering as many as
api.max_in_flight. A burst past what the process can serve is then shed in a millisecond instead of queued until every
request in it times out, and the web UI tries once more a second later (ui/src/api).

The health checks and the metrics are never refused: a process that is busy is not one that is down. The count is per
process; each of the API's processes (app/api/options.py) has its own.

A plain ASGI middleware, not Starlette's BaseHTTPMiddleware: it costs a counter and nothing else per request.
"""
from __future__ import annotations

import json
import threading

# Paths the limit never refuses: the probes and the scrape.
EXEMPT_PREFIXES = ("/v1/health", "/health", "/metrics")

_BODY = json.dumps({"detail": "this process is answering as many requests as it may; try again in a second"}).encode()


class InFlightMiddleware:
    def __init__(self, app, limit: int) -> None:
        self.app = app
        self.limit = limit
        self._lock = threading.Lock()
        self._in_flight = 0

    @property
    def in_flight(self) -> int:
        return self._in_flight

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("path", "").startswith(EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        with self._lock:
            refuse = self._in_flight >= self.limit
            if not refuse:
                self._in_flight += 1
        if refuse:
            _count_refusal()
            await send({"type": "http.response.start", "status": 503, "headers": [
                (b"content-type", b"application/json"), (b"retry-after", b"1"),
                (b"content-length", str(len(_BODY)).encode())]})
            await send({"type": "http.response.body", "body": _BODY})
            return
        try:
            await self.app(scope, receive, send)
        finally:
            with self._lock:
                self._in_flight -= 1


def _count_refusal() -> None:
    try:
        from app.monitoring import get_metrics
        metrics = get_metrics()
        if metrics is not None:
            metrics.inc_api_refused()
    except Exception:                                   # a refusal is not made slower or fails for want of a counter
        pass

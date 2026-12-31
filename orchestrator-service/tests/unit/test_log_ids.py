"""A request's and a task's ids are in every log line they write."""
from __future__ import annotations

import pytest
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient
from structlog.contextvars import get_contextvars

from app.api.middlewares.correlation import CorrelationIDMiddleware
from app.api.middlewares.request_id import RequestIDMiddleware


@pytest.fixture(autouse=True)
def _clean_context():
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


def _app(seen: list[dict]) -> FastAPI:
    app = FastAPI()
    app.add_middleware(CorrelationIDMiddleware)
    app.add_middleware(RequestIDMiddleware)

    @app.get("/ping")
    async def ping():
        seen.append(dict(get_contextvars()))
        return {"ok": True}

    return app


def test_a_requests_ids_are_bound_while_it_runs_and_gone_after():
    seen: list[dict] = []
    client = TestClient(_app(seen))
    response = client.get(
        "/ping", headers={"X-Request-ID": "req-1", "X-Correlation-ID": "corr-1"}
    )
    assert response.status_code == 200
    assert seen == [{"request_id": "req-1", "correlation_id": "corr-1"}]
    assert response.headers["X-Request-ID"] == "req-1"
    assert get_contextvars() == {}


def test_a_generated_id_is_the_one_in_the_log_and_the_header():
    seen: list[dict] = []
    client = TestClient(_app(seen))
    response = client.get("/ping")
    assert seen[0]["request_id"] == response.headers["X-Request-ID"]
    assert seen[0]["correlation_id"] == response.headers["X-Correlation-ID"]


def test_a_task_id_is_bound_from_prerun_to_postrun():
    from celery.signals import task_postrun, task_prerun

    from app.monitoring import celery_signals

    celery_signals.connect_signals()

    class _Task:
        name = "t"
        request = type("R", (), {})()

    task = _Task()
    task_prerun.send(sender=task, task_id="abc-123", task=task, args=(), kwargs={})
    assert get_contextvars().get("task_id") == "abc-123"
    task_postrun.send(
        sender=task, task_id="abc-123", task=task, args=(), kwargs={},
        retval=None, state="SUCCESS",
    )
    assert "task_id" not in get_contextvars()


@pytest.mark.parametrize("sent", ["a" * 129, "my id", "id/x", "id;x"])
def test_a_correlation_id_that_is_not_an_id_is_replaced_not_cut(sent):
    seen: list[dict] = []
    client = TestClient(_app(seen))
    response = client.get("/ping", headers={"X-Correlation-ID": sent})
    got = response.headers["X-Correlation-ID"]
    assert got != sent and len(got) == 36 and seen[0]["correlation_id"] == got


def test_a_correlation_id_of_128_valid_characters_is_kept():
    seen: list[dict] = []
    sent = "b" * 128
    response = TestClient(_app(seen)).get("/ping", headers={"X-Correlation-ID": sent})
    assert response.headers["X-Correlation-ID"] == sent

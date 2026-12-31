"""
app/api/middlewares/correlation.py
────────────────────────────────────
X-Correlation-ID propagation for distributed tracing.

  • If header absent  → generate a new UUID
  • If header present → use it when it is 1 to 128 characters of letters, digits and . _ : - (what the
    gateway accepts); anything else is replaced by a new UUID, not cut, and not rejected, so a webhook is
    never refused for a header a proxy added
  • Echo in response header so callers can correlate across services
"""
from __future__ import annotations

import re
import uuid

from structlog.contextvars import bind_contextvars, unbind_contextvars
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

_HEADER          = "x-correlation-id"
_VALID = re.compile(r"[A-Za-z0-9._:-]{1,128}")   # the same rule as the gateway's


class CorrelationIDMiddleware(BaseHTTPMiddleware):
    """Propagate or generate X-Correlation-ID for every request."""

    async def dispatch(self, request: Request, call_next) -> Response:
        raw = request.headers.get(_HEADER)
        correlation_id = raw if raw and _VALID.fullmatch(raw) else str(uuid.uuid4())

        request.state.correlation_id = correlation_id

        bind_contextvars(correlation_id=correlation_id)
        try:
            response = await call_next(request)
        finally:
            unbind_contextvars("correlation_id")
        response.headers["X-Correlation-ID"] = correlation_id
        return response

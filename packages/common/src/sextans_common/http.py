from __future__ import annotations

import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from sextans_common.ids import Uuid7
from sextans_common.metrics import ServiceMetrics
from sextans_common.structured_logging import LogContext


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Aligns request_id semantics, log context, and HTTP metrics across services."""

    def __init__(self, app, metrics: ServiceMetrics) -> None:
        super().__init__(app)
        self._metrics = metrics

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
        tokens = LogContext.bind(request_id=request_id)
        started = time.monotonic()
        try:
            response = await call_next(request)
        finally:
            LogContext.reset(tokens)
        route = request.scope.get("route")
        route_path = getattr(route, "path", None) or request.url.path
        self._metrics.record_http(
            method=request.method,
            route=route_path,
            status=response.status_code,
            duration_seconds=time.monotonic() - started,
        )
        response.headers["X-Request-ID"] = request_id
        return response

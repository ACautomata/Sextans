from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from typing import Any

from sextans_common import LogContext, LoggingSetup, ServiceMetrics, Uuid7
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from properties.config import Settings
from properties.server import PropertiesMcpServer

LoggingSetup.configure_from_env("molecule-properties")


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Aligns request_id semantics, log context, and HTTP metrics with other services."""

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


class PropertiesApplication:
    """Owns the stateless molecule-properties MCP server and its health routes."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "molecule-properties"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        self._mcp = PropertiesMcpServer(settings).build()
        self._mcp_app = self._mcp.http_app(path="/mcp")
        self.app = Starlette(
            routes=[
                Route("/healthz", self.healthz, methods=["GET"]),
                Route("/readyz", self.readyz, methods=["GET"]),
                Route("/metrics", self.metrics, methods=["GET"]),
                Mount("/", app=self._mcp_app),
            ],
            middleware=[Middleware(RequestIdMiddleware, metrics=self._metrics)],
            lifespan=self.lifespan,
        )

    @asynccontextmanager
    async def lifespan(self, app: Starlette):
        async with self._mcp_app.lifespan(self._mcp_app):
            yield

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        body: dict[str, Any] = {"status": "ok", "checks": {}}
        return JSONResponse(body)


app = PropertiesApplication(Settings.from_env()).app

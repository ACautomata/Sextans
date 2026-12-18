from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from sextans_common import Uuid7
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from properties.config import Settings
from properties.server import PropertiesMcpServer


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Aligns request_id semantics with the control plane and runtime."""

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


class PropertiesApplication:
    """Owns the stateless molecule-properties MCP server and its health routes."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._mcp = PropertiesMcpServer(settings).build()
        self._mcp_app = self._mcp.http_app(path="/mcp")
        self.app = Starlette(
            routes=[
                Route("/healthz", self.healthz, methods=["GET"]),
                Route("/readyz", self.readyz, methods=["GET"]),
                Mount("/", app=self._mcp_app),
            ],
            middleware=[Middleware(RequestIdMiddleware)],
            lifespan=self.lifespan,
        )

    @asynccontextmanager
    async def lifespan(self, app: Starlette):
        async with self._mcp_app.lifespan(self._mcp_app):
            yield

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        body: dict[str, Any] = {"status": "ok", "checks": {}}
        return JSONResponse(body)


app = PropertiesApplication(Settings.from_env()).app

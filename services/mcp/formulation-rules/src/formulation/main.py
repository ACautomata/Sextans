from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from sextans.common import LoggingSetup, RequestIdMiddleware, ServiceMetrics
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from formulation.adapter.db.postgres import PostgresFormulationRepository
from formulation.application.formulation.repository import RepositoryHandle
from formulation.config import Settings
from formulation.server import FormulationMcpServer

LoggingSetup.configure_from_env("formulation-rules")


class FormulationApplication:
    """Owns the formulation-rules MCP server, repository lifecycle and health routes."""

    def __init__(self, settings: Settings, repository: Any | None = None) -> None:
        self._settings = settings
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "formulation-rules"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        self._owns_repository = repository is None
        self._handle = RepositoryHandle(repository)
        self._mcp = FormulationMcpServer(self._handle, settings).build()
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
        if self._owns_repository:
            repository = await PostgresFormulationRepository.connect(self._settings.conninfo())
            self._handle.set(repository)
        try:
            async with self._mcp_app.lifespan(self._mcp_app):
                yield
        finally:
            if self._owns_repository and self._handle.initialized:
                await self._handle.current.close()
                self._handle.clear()

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        try:
            healthy = await self._handle.ping()
        except Exception:
            healthy = False
        body = {
            "status": "ok" if healthy else "degraded",
            "checks": {"postgres": "ok" if healthy else "error"},
        }
        return JSONResponse(body, status_code=200 if healthy else 503)


app = FormulationApplication(Settings.from_env()).app

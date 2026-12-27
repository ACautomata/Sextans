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

from properties.adapter.db.postgres import PostgresPublicationRepository
from properties.application.properties.publication import InMemoryPublicationRepository
from properties.config import Settings
from properties.server import PropertiesMcpServer

LoggingSetup.configure_from_env("molecule-properties")


class PropertiesApplication:
    """Owns the stateless molecule-properties MCP server and its health routes."""

    def __init__(self, settings: Settings, repository=None, conformer_generator=None) -> None:
        self._settings = settings
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "molecule-properties"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        self._owns_repository = repository is None and settings.database_url is not None
        self._repository = repository or (
            None if self._owns_repository else InMemoryPublicationRepository()
        )
        self._server = PropertiesMcpServer(settings, self._repository, conformer_generator)
        self._mcp = self._server.build()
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
            self._repository = await PostgresPublicationRepository.connect(
                self._settings.conninfo()
            )
            self._server.set_repository(self._repository)
        try:
            async with self._mcp_app.lifespan(self._mcp_app):
                yield
        finally:
            if self._owns_repository and self._repository is not None:
                await self._repository.close()

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        body: dict[str, Any] = {"status": "ok", "checks": {"publication": "ok"}}
        return JSONResponse(body)


app = PropertiesApplication(Settings.from_env()).app

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from sextans_common import ServiceMetrics
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from collaboration.adapter.control_plane import ControlPlaneCollaborationGateway
from collaboration.config import Settings
from collaboration.server import CollaborationMcpServer


class CollaborationApplication:
    def __init__(self, settings: Settings) -> None:
        self._gateway = ControlPlaneCollaborationGateway(settings.control_plane_url)
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "collaboration"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        self._mcp_app = (
            CollaborationMcpServer(settings, self._gateway).build().http_app(path="/mcp")
        )
        self.app = Starlette(
            routes=[
                Route("/healthz", self.healthz),
                Route("/readyz", self.readyz),
                Route("/metrics", self.metrics),
                Mount("/", app=self._mcp_app),
            ],
            lifespan=self.lifespan,
        )

    @asynccontextmanager
    async def lifespan(self, app: Starlette):
        async with self._mcp_app.lifespan(self._mcp_app):
            yield
        await self._gateway.aclose()

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)

    async def readyz(self, request: Request) -> JSONResponse:
        healthy = await self._gateway.ready()
        return JSONResponse(
            {
                "status": "ok" if healthy else "degraded",
                "checks": {"control_plane": "ok" if healthy else "error"},
            },
            status_code=200 if healthy else 503,
        )


app = CollaborationApplication(Settings.from_env()).app

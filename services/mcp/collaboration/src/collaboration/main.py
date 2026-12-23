from __future__ import annotations

from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from collaboration.adapter.control_plane import ControlPlaneCollaborationGateway
from collaboration.config import Settings
from collaboration.server import CollaborationMcpServer


class CollaborationApplication:
    def __init__(self, settings: Settings) -> None:
        self._gateway = ControlPlaneCollaborationGateway(settings.control_plane_url)
        self._mcp_app = (
            CollaborationMcpServer(settings, self._gateway).build().http_app(path="/mcp")
        )
        self.app = Starlette(
            routes=[Route("/healthz", self.healthz), Mount("/", app=self._mcp_app)],
            lifespan=self.lifespan,
        )

    @asynccontextmanager
    async def lifespan(self, app: Starlette):
        async with self._mcp_app.lifespan(self._mcp_app):
            yield
        await self._gateway.aclose()

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})


app = CollaborationApplication(Settings.from_env()).app

from __future__ import annotations

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


class WorkerHealthApplication:
    """Minimal container-internal health server for solver-worker (no JWT, no MCP)."""

    def __init__(self) -> None:
        self.app = Starlette(
            routes=[Route("/healthz", self.healthz, methods=["GET"])],
        )

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})


app = WorkerHealthApplication().app

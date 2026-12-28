from __future__ import annotations

from fastmcp import FastMCP
from sextans.common.mcp_auth import InternalJwtVerifier

from planning.config import Settings


class PlanningMcpServer:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def build(self) -> FastMCP:
        auth = InternalJwtVerifier(
            self._settings.internal_jwt_secret,
            required_scope=self._settings.required_scope,
        )
        return FastMCP("Sextans Experiment Planning", auth=auth)

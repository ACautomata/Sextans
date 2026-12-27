from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from pydantic import ValidationError
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.contracts import (
    CreateTeammateInput,
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
    TeammateSuggestion,
)

from collaboration.adapter.control_plane import ControlPlaneCollaborationGateway
from collaboration.config import Settings
from collaboration.tools import CollaborationBoardAdapter

logger = logging.getLogger(__name__)


class CollaborationToolbox:
    def __init__(self, gateway: ControlPlaneCollaborationGateway) -> None:
        self._gateway = gateway

    @staticmethod
    def _claims() -> dict[str, Any]:
        access = get_access_token()
        return dict(access.claims or {}) if access is not None else {}

    @staticmethod
    def _error(code: MCPErrorCode, message: str, *, retryable: bool = False) -> dict[str, Any]:
        return MCPErrorEnvelope(
            error=MCPError(code=code, message=message, retryable=retryable)
        ).model_dump(mode="json")

    async def create_teammate(
        self,
        name: str,
        task: str,
        idempotency_key: str = "",
        tool_call_id: str = "",
        tools: list[str] | None = None,
        context_refs: list[str] | None = None,
        budget: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """创建一个独立后台协作者；立即返回任务身份，不等待其完成。"""
        claims = self._claims()
        try:
            request = CreateTeammateInput.model_validate(
                {
                    "name": name,
                    "task": task,
                    "tools": tools or [],
                    "context_refs": context_refs or [],
                    "idempotency_key": idempotency_key,
                    "tool_call_id": tool_call_id,
                    "budget": budget or {},
                }
            )
            response = await self._gateway.create(
                str(claims.get("session_id", "")),
                str(get_access_token().token),
                request.model_dump(mode="json"),
            )
        except ValidationError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("collaboration create failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "协作控制面暂不可用", retryable=True
            )
        if response.status_code >= 400:
            return self._response_error(response)
        return response.json()

    async def get_teammate(self, teammate_id: str) -> dict[str, Any]:
        """读取主助手有权访问的协作者状态与结果摘要。"""
        claims = self._claims()
        try:
            response = await self._gateway.get(
                str(claims.get("session_id", "")), teammate_id, str(get_access_token().token)
            )
        except Exception:
            logger.exception("collaboration read failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "协作控制面暂不可用", retryable=True
            )
        if response.status_code >= 400:
            return self._response_error(response)
        return {"ok": True, **response.json()}

    async def suggest_teammate(self, name: str, task: str, reason: str) -> dict[str, Any]:
        """建议主助手新增角色；此工具永远不创建协作者或扩大权限。"""
        try:
            return TeammateSuggestion(name=name, task=task, reason=reason).model_dump(mode="json")
        except ValidationError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))

    def _response_error(self, response) -> dict[str, Any]:
        try:
            payload = response.json()
            message = str(payload.get("message", "协作请求被拒绝"))
        except ValueError:
            message = "协作控制面暂不可用"
        code = (
            MCPErrorCode.FORBIDDEN
            if response.status_code in {401, 403}
            else MCPErrorCode.INVALID_INPUT
        )
        if response.status_code >= 500:
            code = MCPErrorCode.UPSTREAM_UNAVAILABLE
        return self._error(code, message, retryable=response.status_code >= 500)


class CollaborationMcpServer:
    def __init__(self, settings: Settings, gateway: ControlPlaneCollaborationGateway) -> None:
        self._settings = settings
        self._toolbox = CollaborationToolbox(gateway)
        self._board_tools = CollaborationBoardAdapter(gateway, self._toolbox)

    def build(self) -> FastMCP:
        mcp = FastMCP(
            name="collaboration",
            instructions="主助手创建和读取临时后台协作者；协作者只能建议新角色。",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret, self._settings.required_scope
            ),
        )
        mcp.tool(name="create_teammate")(self._toolbox.create_teammate)
        mcp.tool(name="get_teammate")(self._toolbox.get_teammate)
        mcp.tool(name="suggest_teammate")(self._toolbox.suggest_teammate)
        mcp.tool(name="create_team_task")(self._board_tools.create)
        mcp.tool(name="update_team_task")(self._board_tools.update)
        mcp.tool(name="list_team_tasks")(self._board_tools.list)
        mcp.tool(name="send_team_message")(self._board_tools.send)
        return mcp

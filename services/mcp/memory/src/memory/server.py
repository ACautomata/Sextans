from __future__ import annotations

from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from sextans_common.mcp_auth import InternalJwtVerifier
from sextans_contracts import MCPErrorCode, MCPErrorEnvelope
from sextans_contracts.memory import (
    HotNoteContent,
)

from memory.application.hot_note.model import (
    ActorIdentity,
    HotNoteConflict,
    HotNoteForbidden,
    HotNoteNotFound,
)
from memory.application.hot_note.repository import HotNoteRepository, TaskAccessRepository
from memory.application.hot_note.use_case import HotNoteUseCase
from memory.config import Settings


class MemoryToolbox:
    def __init__(self, repository: HotNoteRepository, access: TaskAccessRepository) -> None:
        self._use_case = HotNoteUseCase(repository, access)

    @staticmethod
    def _identity(session_id: UUID) -> ActorIdentity:
        access = get_access_token()
        claims = dict(access.claims or {}) if access is not None else {}
        return ActorIdentity(
            tenant_id=UUID(str(claims["tenant_id"])),
            user_id=UUID(str(claims["user_id"])),
            session_id=session_id,
            role=str(claims.get("role", "")),
        )

    @staticmethod
    def _bound_session(arguments_session_id: UUID) -> ActorIdentity:
        access = get_access_token()
        claims = dict(access.claims or {}) if access is not None else {}
        token_session = claims.get("session_id")
        if not token_session or UUID(str(token_session)) != arguments_session_id:
            raise HotNoteForbidden(str(arguments_session_id))
        return MemoryToolbox._identity(arguments_session_id)

    @staticmethod
    def _failure(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, HotNoteConflict):
            return MCPErrorEnvelope.failure(
                MCPErrorCode.VERSION_CONFLICT,
                "热点笔记版本已变化，请重新读取后更新",
                details={
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                },
            )
        if isinstance(exc, HotNoteNotFound):
            return MCPErrorEnvelope.failure(MCPErrorCode.NOT_FOUND, "研发任务不存在")
        if isinstance(exc, (HotNoteForbidden, PermissionError)):
            return MCPErrorEnvelope.failure(MCPErrorCode.PERMISSION_DENIED, "无权访问该热点笔记")
        if isinstance(exc, (KeyError, ValueError, TypeError)):
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "身份或工具参数无效")
        if isinstance(exc, TimeoutError):
            return MCPErrorEnvelope.failure(
                MCPErrorCode.TIMEOUT, "记忆服务响应超时", retryable=True
            )
        return MCPErrorEnvelope.failure(
            MCPErrorCode.UPSTREAM_UNAVAILABLE, "记忆服务暂不可用", retryable=True
        )

    async def read(self, session_id: UUID) -> dict[str, Any]:
        """显式读取研发任务当前热点；不会自动召回或注入其他上下文。"""
        try:
            identity = self._bound_session(session_id)
            result = await self._use_case.read(identity, session_id)
            return result.model_dump(mode="json")
        except Exception as exc:
            return self._failure(exc)

    async def update(
        self, session_id: UUID, expected_version: int, content: HotNoteContent
    ) -> dict[str, Any]:
        """以预期版本修订 Agent 自己维护的热点摘要；SQL 文本仅保存不执行。"""
        try:
            identity = self._bound_session(session_id)
            result = await self._use_case.update(identity, session_id, expected_version, content)
            return result.model_dump(mode="json")
        except Exception as exc:
            return self._failure(exc)

    async def history(self, session_id: UUID, limit: int = 50) -> dict[str, Any]:
        """按权限读取 Agent 热点摘要的历史版本，不包含原始运行记录。"""
        try:
            identity = self._bound_session(session_id)
            result = await self._use_case.history(identity, session_id, limit)
            return result.model_dump(mode="json")
        except Exception as exc:
            return self._failure(exc)


class MemoryMcpServer:
    def __init__(
        self, repository: HotNoteRepository, access: TaskAccessRepository, settings: Settings
    ) -> None:
        self._repository = repository
        self._access = access
        self._settings = settings

    def build(self) -> FastMCP:
        auth = InternalJwtVerifier(
            self._settings.internal_jwt_secret, required_scope=self._settings.required_scope
        )
        mcp = FastMCP("Sextans Agent Memory", auth=auth)
        toolbox = MemoryToolbox(self._repository, self._access)
        mcp.tool(name="memory_hot_note_read")(toolbox.read)
        mcp.tool(name="memory_hot_note_update")(toolbox.update)
        mcp.tool(name="memory_hot_note_history")(toolbox.history)
        return mcp

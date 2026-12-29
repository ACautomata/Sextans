from __future__ import annotations

from typing import Any

from fastmcp.server.dependencies import get_access_token
from sextans.contracts import MCPErrorCode


class CollaborationBoardAdapter:
    """Thin public MCP adapter; authorization and state transitions live in the control plane."""

    def __init__(self, gateway, errors) -> None:
        self._gateway = gateway
        self._errors = errors

    @staticmethod
    def _identity() -> tuple[str, str, str]:
        access = get_access_token()
        claims = dict(access.claims or {}) if access is not None else {}
        return (
            str(claims.get("session_id", "")),
            str(access.token),
            str(claims.get("request_id", "")),
        )

    async def _call(self, path: str, payload: dict[str, Any], board_task_id: str | None = None):
        task_id, token, _ = self._identity()
        try:
            if board_task_id is not None:
                response = await self._gateway.update(task_id, board_task_id, token, payload)
            else:
                response = await self._gateway.request(task_id, path, token, payload)
        except Exception:
            return self._errors._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE,
                "协作控制面暂不可用",
                retryable=True,
            )
        if response.status_code >= 400:
            return self._errors._response_error(response)
        return {"ok": True, **response.json()}

    async def _actors(self) -> dict[str, str]:
        task_id, token, _ = self._identity()
        response = await self._gateway.request(task_id, "teammates", token)
        if response.status_code >= 400:
            return {}
        return {item["name"]: item["actor_id"] for item in response.json().get("teammates", [])}

    async def create(
        self,
        title: str,
        assignee_actor_id: str,
        detail: str = "",
        requires_numerical: bool = False,
        parent_task_id: str | None = None,
        dependency_ids: list[str] | None = None,
        idempotency_key: str = "",
    ) -> dict:
        """创建团队任务。

        requires_numerical 标记数值任务且创建后不可修改；协作者须提供 parent_task_id。
        """
        _, _, request_id = self._identity()
        return await self._call(
            "team-tasks",
            {
                "title": title,
                "detail": detail,
                "requires_numerical": requires_numerical,
                "assignee_actor_id": assignee_actor_id,
                "parent_task_id": parent_task_id,
                "dependency_ids": dependency_ids or [],
                "idempotency_key": idempotency_key or f"{request_id}:create-team-task",
            },
        )

    async def update(
        self,
        task_id: str,
        expected_version: int,
        status: str,
        result: str | None = None,
        blocked_reason: str | None = None,
        assignee_actor_id: str | None = None,
        record_refs: list[str] | None = None,
    ) -> dict:
        """按乐观版本推进自己的任务；主助手可重分配未完成任务。"""
        return await self._call(
            "team-tasks",
            {
                "expected_version": expected_version,
                "status": status,
                "result": result,
                "blocked_reason": blocked_reason,
                "assignee_actor_id": assignee_actor_id,
                "record_refs": record_refs or [],
            },
            task_id,
        )

    async def list(self) -> dict:
        """读取当前研发任务授权范围内的共享任务看板。"""
        return await self._call("team-tasks", None)

    async def send(
        self,
        task_id: str,
        recipient_actor_id: str,
        content: str,
        causal_id: str | None = None,
        record_refs: list[str] | None = None,
        idempotency_key: str = "",
    ) -> dict:
        """向主助手或协作者发送具有因果和任务关联的定向消息。"""
        _, _, request_id = self._identity()
        return await self._call(
            "team-messages",
            {
                "task_id": task_id,
                "recipient_actor_id": recipient_actor_id,
                "content": content,
                "idempotency_key": idempotency_key or f"{request_id}:team-message",
                "causal_id": causal_id,
                "correlation_id": task_id,
                "record_refs": record_refs or [],
            },
        )

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sextans.common import Uuid7


class OperationIdentityConflict(RuntimeError):
    """A globally unique operation identity is already owned by another session."""


@dataclass(frozen=True)
class Operation:
    operation_id: str
    session_id: UUID
    tool_call_id: str
    tool_name: str
    correlation_id: str
    idempotency_key: str
    status: str
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    run_id: str = ""
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    work_id: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in {"completed", "failed", "cancelled", "indeterminate"}

    def unknown_outcome_error(self) -> dict[str, Any]:
        if isinstance(self.error, dict) and self.error.get("code"):
            return self.error
        return {
            "code": "OUTCOME_UNKNOWN",
            "message": "工具是否已执行尚未确定，请先按幂等键恢复原结果",
            "retryable": False,
            "details": {
                "tool": self.tool_name,
                "idempotency_key": self.idempotency_key,
            },
        }


class OperationResultBuilder:
    """Builds accepted-operation envelopes returned before background work finishes."""

    def accepted(
        self, context: Any, tool_name: str, operation_id: str | None = None
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "pending": True,
            "operation_id": operation_id or str(Uuid7.new()),
            "correlation_id": context.tool_call_id,
            "idempotency_key": context.tool_call_id,
            "tool_name": tool_name,
        }


OperationResult = OperationResultBuilder()

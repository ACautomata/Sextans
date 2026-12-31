from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ToolContext:
    """Per-call identity forwarded to MCP servers as an internal JWT."""

    tenant_id: str
    user_id: str
    session_id: str
    request_id: str
    tool_call_id: str
    role: str | None = None
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    allowed_tools: tuple[str, ...] | None = None
    teammate_id: str | None = None
    execution_id: str | None = None
    goal: dict[str, Any] | None = None
    run_id: str | None = None


@runtime_checkable
class ToolInvoker(Protocol):
    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]: ...


@runtime_checkable
class TimedToolInvoker(ToolInvoker, Protocol):
    """A ToolInvoker that declares the time budget for one call, including retries."""

    @property
    def timeout_seconds(self) -> float: ...

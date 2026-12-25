from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from sextans_contracts.version import SCHEMA_VERSION


class ActorKind(StrEnum):
    """Authoritative actor categories and shared actor-scope predicates.

    Cross-service policies must use these methods instead of scattering raw
    ``actor_kind == "teammate"`` comparisons; the underlying wire values remain
    unchanged lowercase strings.
    """

    USER = "user"
    MAIN_ASSISTANT = "main_assistant"
    TEAMMATE = "teammate"
    MCP = "mcp"
    SYSTEM = "system"

    @classmethod
    def is_teammate(cls, value: str | None) -> bool:
        return value == cls.TEAMMATE

    @classmethod
    def is_main_assistant(cls, value: str | None) -> bool:
        return value == cls.MAIN_ASSISTANT

    @classmethod
    def is_runtime_actor(cls, value: str | None) -> bool:
        return value in (cls.MAIN_ASSISTANT, cls.TEAMMATE)

    @classmethod
    def teammate_actor_id(cls, teammate_id: UUID | str) -> str:
        return f"{cls.TEAMMATE}:{teammate_id}"

    @classmethod
    def teammate_id_from_actor_id(cls, actor_id: str) -> str | None:
        prefix = f"{cls.TEAMMATE}:"
        if not actor_id.startswith(prefix):
            return None
        value = actor_id.removeprefix(prefix)
        return value or None


class EventActor(BaseModel):
    kind: Literal["user", "main_assistant", "teammate", "mcp", "system"]
    id: str


class EventEnvelope(BaseModel):
    """One durable fact; ``sequence``, not wall-clock time, orders a research task."""

    schema_version: str = SCHEMA_VERSION
    event_id: str
    research_task_id: UUID
    actor: EventActor
    sequence: int = Field(ge=1)
    causal_id: str | None = None
    correlation_id: str
    occurred_at: datetime
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class OperationCompletionRequest(BaseModel):
    operation_id: str
    tool_call_id: str
    tool_name: str
    correlation_id: str
    event_id: str
    status: Literal["completed", "failed"]
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class OperationAcceptedData(BaseModel):
    run_id: str
    tenant_id: str
    operation_id: str
    tool_call_id: str
    tool_name: str
    correlation_id: str


class OperationCompletedData(BaseModel):
    run_id: str
    tenant_id: str
    operation_id: str
    tool_call_id: str
    tool_name: str
    correlation_id: str
    status: Literal["completed", "failed", "cancelled"]
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class OperationWaitingData(BaseModel):
    run_id: str
    tenant_id: str
    operation_ids: list[str]


class OperationWakeup(BaseModel):
    run_id: str = ""
    event_id: str
    operation_id: str
    tool_call_id: str
    tool_name: str
    correlation_id: str
    status: Literal["completed", "failed", "cancelled"]
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


__all__ = [
    "ActorKind",
    "EventActor",
    "EventEnvelope",
    "EventReceipt",
    "OperationAcceptedData",
    "OperationCompletedData",
    "OperationWaitingData",
    "OperationWakeup",
    "OperationCompletionRequest",
]


class EventReceipt(BaseModel):
    """Durable identity returned when an external event enters the Inbox."""

    event_id: str
    research_task_id: UUID
    sequence: int = Field(ge=1)

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

SCHEMA_VERSION = "1"


class ErrorCode(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    DATA_MISSING = "DATA_MISSING"
    TIMEOUT = "TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    CONFLICT = "CONFLICT"
    INTERNAL = "INTERNAL"


class SSEEventType(StrEnum):
    MESSAGE_DELTA = "message.delta"
    MESSAGE_COMPLETED = "message.completed"
    TOOL_CALL_STARTED = "tool_call.started"
    TOOL_CALL_COMPLETED = "tool_call.completed"
    REVIEW_DECIDED = "review.decided"
    ARTIFACT_CREATED = "artifact.created"
    SKILL_ACTIVATED = "skill.activated"
    SKILL_DEACTIVATED = "skill.deactivated"
    INTERRUPT_REQUESTED = "interrupt.requested"
    INTERRUPT_RESOLVED = "interrupt.resolved"
    SESSION_STATUS = "session.status"
    ERROR = "error"
    RUN_COMPLETED = "run.completed"


class ContentBlock(BaseModel):
    type: Literal["text"] = "text"
    text: str


class SSEEvent(BaseModel):
    schema_version: str = SCHEMA_VERSION
    id: str
    type: SSEEventType
    session_id: str
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class RuntimeMessage(BaseModel):
    id: UUID
    seq: int
    content: list[ContentBlock]


class RuntimeRunRequest(BaseModel):
    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    stage: Literal["molecule", "formulation", "material"]
    message: RuntimeMessage
    request_id: str


class RunAccepted(BaseModel):
    run_id: str


class ErrorResponse(BaseModel):
    code: ErrorCode
    message: str
    request_id: str | None = None


class SchemaExporter:
    """JSON Schema snapshots for cross-language consumers (TS validation, contract tests)."""

    @staticmethod
    def export() -> dict[str, dict[str, Any]]:
        return {
            "sse_event.schema.json": SSEEvent.model_json_schema(),
            "runtime_run_request.schema.json": RuntimeRunRequest.model_json_schema(),
            "error_response.schema.json": ErrorResponse.model_json_schema(),
        }


__all__ = [
    "SCHEMA_VERSION",
    "ContentBlock",
    "ErrorCode",
    "ErrorResponse",
    "RunAccepted",
    "RuntimeMessage",
    "RuntimeRunRequest",
    "SSEEvent",
    "SSEEventType",
    "SchemaExporter",
]

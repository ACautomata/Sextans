from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from sextans_contracts.version import SCHEMA_VERSION


class EventActor(BaseModel):
    kind: Literal["user", "main_assistant", "mcp", "system"]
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


__all__ = ["EventActor", "EventEnvelope"]

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sextans_common import Uuid7
from sextans_contracts import EventActor, EventEnvelope


@dataclass(frozen=True)
class EventInput:
    research_task_id: UUID
    actor_kind: str
    actor_id: str
    type: str
    correlation_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    causal_id: str | None = None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    event_id: str = field(default_factory=lambda: str(Uuid7.new()))


@dataclass(frozen=True)
class ReceivedEvent:
    event: EventEnvelope
    duplicate: bool = False


class EventReceiptFactory:
    @staticmethod
    def envelope(source: EventInput, sequence: int) -> EventEnvelope:
        return EventEnvelope(
            event_id=source.event_id,
            research_task_id=source.research_task_id,
            actor=EventActor(kind=source.actor_kind, id=source.actor_id),
            sequence=sequence,
            causal_id=source.causal_id,
            correlation_id=source.correlation_id,
            occurred_at=source.occurred_at,
            type=source.type,
            payload=source.payload,
        )

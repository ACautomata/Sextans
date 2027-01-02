from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import EventActor, EventEnvelope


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


class EventEnvelopeFactory:
    def envelope(self, source: EventInput, sequence: int) -> EventEnvelope:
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


EventReceiptFactory = EventEnvelopeFactory()


@dataclass(frozen=True)
class DispatchDecision:
    run_id: str
    request: Any | None = None
    # The goal gate (pause, block or retry backoff) held every receipt unconsumed.
    goal_held: bool = False


@dataclass(frozen=True)
class DispatchResult:
    run_id: str | None
    started: bool
    queued: int


class MainRunSchedulingPolicy:
    """One task owns one active main run; waiting does not hold a run lease."""

    MAIN_RUN_TRIGGERS = frozenset(
        {
            "goal.started",
            "user.message.received",
            "collaboration.message.received",
            "mcp.operation.completed",
            "mcp.operation.failed",
            "teammate.completed",
            "teammate.failed",
            "teammate.cancelled",
            "team.task.completed",
            "team.task.failed",
            "team.task.cancelled",
        }
    )

    PRIORITY = (
        "run.cancel_requested",
        "interrupt.rejected",
        "interrupt.confirmed",
        "mcp.operation.completed",
        "mcp.operation.failed",
        "user.message.received",
        "collaboration.message.received",
        "team.task.ready",
        "team.task.completed",
        "team.task.failed",
        "team.task.cancelled",
    )

    def can_start(self, run_state: str) -> bool:
        return run_state in {"idle", "waiting", "interrupted", "cancelled"}

    def lease_expired(self, claimed_at: datetime, now: datetime, lease_seconds: int) -> bool:
        return (now - claimed_at).total_seconds() > lease_seconds

    def priority(self, event_type: str) -> int:
        try:
            return self.PRIORITY.index(event_type)
        except ValueError:
            return len(self.PRIORITY)

    def matching_wait(self, pending: list[dict[str, Any]], event: EventEnvelope) -> bool:
        if event.type not in {
            "mcp.operation.completed",
            "mcp.operation.failed",
            "teammate.completed",
            "teammate.failed",
            "teammate.cancelled",
        }:
            return False
        operation_id = event.payload.get("operation_id")
        return any(item.get("operation_id") == operation_id for item in pending)


MainRunPolicy = MainRunSchedulingPolicy()

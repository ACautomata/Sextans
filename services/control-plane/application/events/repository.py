from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans_contracts import EventEnvelope

from application.events.model import DispatchDecision, EventInput, ReceivedEvent
from application.session.repository import AgentRuntimeGateway


class EventRepository(Protocol):
    def receive(self, event: EventInput) -> ReceivedEvent: ...

    def events_for_task(self, task_id: UUID) -> list[EventEnvelope]: ...


class TaskEventDispatcher(Protocol):
    def dispatch(self, task_id: UUID, run_id: str) -> DispatchDecision: ...


class TaskRunRelay(Protocol):
    def publish_pending(self, runtime: AgentRuntimeGateway, limit: int = 50) -> int: ...

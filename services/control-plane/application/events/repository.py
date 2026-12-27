from __future__ import annotations

from collections.abc import Callable
from typing import Protocol
from uuid import UUID

from sextans.contracts import EventEnvelope

from application.events.model import DispatchDecision, EventInput, ReceivedEvent
from application.session.model import Session
from application.session.repository import AgentRuntimeGateway


class EventRepository(Protocol):
    def receive(self, event: EventInput) -> ReceivedEvent: ...

    def events_for_task(self, task_id: UUID) -> list[EventEnvelope]: ...


class TaskEventDispatcher(Protocol):
    def dispatch(self, task_id: UUID, run_id: str) -> DispatchDecision: ...


class StopEventRepository(Protocol):
    def accept_stop(
        self, event: EventInput, local_stop: Callable[[], Session | None] | None
    ) -> ReceivedEvent: ...

    def has_pending_run(self, run_id: str | None) -> bool: ...


class TaskRunRelay(Protocol):
    def publish_pending(self, runtime: AgentRuntimeGateway, limit: int = 50) -> int: ...

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans_contracts import EventEnvelope

from application.events.model import EventInput, ReceivedEvent


class EventRepository(Protocol):
    def receive(self, event: EventInput) -> ReceivedEvent: ...

    def events_for_task(self, task_id: UUID) -> list[EventEnvelope]: ...

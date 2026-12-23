from __future__ import annotations

from application.events.model import EventInput, ReceivedEvent
from application.events.repository import EventRepository


class ReceiveEvent:
    def __init__(self, events: EventRepository) -> None:
        self._events = events

    def execute(self, event: EventInput) -> ReceivedEvent:
        return self._events.receive(event)

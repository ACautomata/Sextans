from __future__ import annotations

from typing import Any
from uuid import UUID

from sextans_contracts import SSEEventType

from runtime_app.events import EventActorEnvelope, EventWriter


class SessionEventEmitter:
    """Publishes graph events together with the canonical actor identity in graph state."""

    def __init__(self, events: EventWriter) -> None:
        self._events = events

    async def emit(
        self, state: dict[str, Any], event_type: SSEEventType, data: dict[str, Any]
    ) -> None:
        session_id = state.get("session_id")
        if not session_id:
            return
        payload = EventActorEnvelope.from_state(state, data)
        await self._events.emit(UUID(str(session_id)), event_type, payload)

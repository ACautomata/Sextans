from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sextans_contracts import SSEEventType
from sextans_contracts.memory import (
    DeclarativeMemoryEvent,
    HotNoteRevision,
    MemoryIndexRevision,
)


@dataclass(frozen=True)
class DeclaredIndexEvents:
    index: MemoryIndexRevision
    events: tuple[DeclarativeMemoryEvent, ...]


@dataclass(frozen=True)
class DeclaredMemoryEvents:
    note: HotNoteRevision
    events: tuple[DeclarativeMemoryEvent, ...]


class MemoryEventTranslator:
    """Validates declarative tool events; no memory persistence belongs in ReAct."""

    @staticmethod
    def update(payload: dict[str, Any]) -> DeclaredMemoryEvents | None:
        if payload.get("ok") is not True or not isinstance(payload.get("note"), dict):
            return None
        note = HotNoteRevision.model_validate(payload["note"])
        raw_events = payload.get("events")
        if not isinstance(raw_events, list):
            return None
        events = tuple(DeclarativeMemoryEvent.model_validate(item) for item in raw_events)
        if len(events) != 1:
            return None
        event = events[0]
        if (
            event.type != SSEEventType.MEMORY_HOT_NOTE_UPDATED.value
            or event.revision_id != note.revision_id
            or event.version != note.version
            or event.content_sha256 != note.content_sha256
        ):
            raise ValueError("memory declaration does not match its note revision")
        return DeclaredMemoryEvents(note, events)

    @staticmethod
    def index_update(payload: dict[str, Any]) -> DeclaredIndexEvents | None:
        if payload.get("ok") is not True or not isinstance(payload.get("index"), dict):
            return None
        index = MemoryIndexRevision.model_validate(payload["index"])
        raw_events = payload.get("events")
        if not isinstance(raw_events, list):
            return None
        events = tuple(DeclarativeMemoryEvent.model_validate(item) for item in raw_events)
        if not events:
            return None
        expected = (
            SSEEventType.MEMORY_INDEX_CREATED.value
            if index.version == 1
            else SSEEventType.MEMORY_INDEX_REVISED.value
        )
        for event in events:
            if (
                event.type != expected
                or event.revision_id != index.index_id
                or event.version != index.version
                or event.content_sha256 != index.content_sha256
                or event.data.get("provenance") != "agent_summary"
            ):
                raise ValueError("memory declaration does not match its index revision")
        return DeclaredIndexEvents(index, events)

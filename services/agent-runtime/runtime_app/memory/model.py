from __future__ import annotations

from dataclasses import dataclass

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

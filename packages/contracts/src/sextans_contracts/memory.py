from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sextans_contracts.version import SCHEMA_VERSION


class HotNoteContent(BaseModel):
    """Agent-authored summary data. Query text is never executable input."""

    model_config = ConfigDict(extra="forbid")

    goal: str = Field(default="", max_length=10000)
    hotspots: list[str] = Field(default_factory=list, max_length=100)
    hypotheses: list[str] = Field(default_factory=list, max_length=100)
    unresolved_questions: list[str] = Field(default_factory=list, max_length=100)
    retrieval_manual: str = Field(default="", max_length=30000)
    # RawArchiveRecord.id references from #116; references never execute or mutate archive data.
    source_refs: list[UUID] = Field(default_factory=list, max_length=100)


class HotNoteReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID


class HotNoteUpdateInput(HotNoteReadInput):
    expected_version: int = Field(ge=0)
    content: HotNoteContent


class HotNoteHistoryInput(HotNoteReadInput):
    limit: int = Field(default=50, ge=1, le=100)


class HotNoteRevision(BaseModel):
    schema_version: str = SCHEMA_VERSION
    revision_id: UUID
    tenant_id: UUID
    session_id: UUID
    version: int = Field(ge=1)
    content: HotNoteContent
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    previous_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    author_id: UUID
    created_at: datetime
    provenance: Literal["agent_summary"] = "agent_summary"


class DeclarativeMemoryEvent(BaseModel):
    type: Literal["memory.hot_note.updated"]
    event_id: UUID
    session_id: UUID
    version: int
    revision_id: UUID
    content_sha256: str
    actor_id: UUID
    created_at: datetime
    # Declarative projection metadata only: note content remains in the revision.
    data: dict[str, Any] = Field(default_factory=dict)


class HotNoteReadOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    version: int = Field(ge=0)
    note: HotNoteRevision | None

    @model_validator(mode="after")
    def current_version_matches_note(self) -> HotNoteReadOutput:
        expected = self.note.version if self.note else 0
        if self.version != expected:
            raise ValueError("version must match the returned note")
        return self


class HotNoteUpdateOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    version: int
    note: HotNoteRevision
    events: list[DeclarativeMemoryEvent]


class HotNoteHistoryOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    versions: list[HotNoteRevision]


class HotNoteVersionConflictDetails(BaseModel):
    expected_version: int
    actual_version: int


__all__ = [
    "DeclarativeMemoryEvent",
    "HotNoteContent",
    "HotNoteHistoryInput",
    "HotNoteHistoryOutput",
    "HotNoteReadInput",
    "HotNoteReadOutput",
    "HotNoteRevision",
    "HotNoteUpdateInput",
    "HotNoteUpdateOutput",
    "HotNoteVersionConflictDetails",
]

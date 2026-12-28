from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sextans.contracts.version import SCHEMA_VERSION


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
    # Saved query syntax only: auto-injected as read-only note data, never executed.
    sql_templates: list[str] = Field(default_factory=list, max_length=20)


class HotNoteReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID


class HotNoteUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    expected_version: int = Field(ge=0)
    content: HotNoteContent


class HotNoteHistoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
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
    type: Literal["memory.hot_note.updated", "memory.index.created", "memory.index.revised"]
    event_id: UUID
    session_id: UUID
    version: int
    revision_id: UUID
    content_sha256: str
    actor_id: UUID
    created_at: datetime
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    memory_actor_id: str = "main"
    # Declarative projection metadata only: note content remains in the revision.
    data: dict[str, Any] = Field(default_factory=dict)


class MemoryIndexReference(BaseModel):
    """Immutable pointer to a raw record; no payload or prompt copy is stored."""

    model_config = ConfigDict(extra="forbid")
    record_id: UUID
    kind: str = Field(min_length=1, max_length=100)
    sequence: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    role: str = Field(min_length=1, max_length=100)


class MemoryIndexCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    index_id: UUID | None = None
    idempotency_key: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=2000)
    summary: str = Field(min_length=1, max_length=12000)
    tags: list[str] = Field(default_factory=list, max_length=50)
    record_refs: list[UUID] = Field(min_length=1, max_length=100)


class MemoryIndexReviseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    index_id: UUID
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=2000)
    summary: str = Field(min_length=1, max_length=12000)
    tags: list[str] = Field(default_factory=list, max_length=50)
    record_refs: list[UUID] = Field(min_length=1, max_length=100)


class MemoryIndexRevision(BaseModel):
    schema_version: str = SCHEMA_VERSION
    index_id: UUID
    tenant_id: UUID
    session_id: UUID
    version: int = Field(ge=1)
    idempotency_key: str
    reason: str
    summary: str
    tags: list[str]
    record_refs: list[MemoryIndexReference]
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    user_id: UUID
    actor_id: str
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    actor_role: str = "member"
    created_at: datetime
    provenance: Literal["agent_summary"] = "agent_summary"


class MemoryIndexOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    index: MemoryIndexRevision
    events: list[DeclarativeMemoryEvent]


class MemoryIndexListOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    indexes: list[MemoryIndexRevision]


class MemoryIndexQueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    sql: str = Field(min_length=1, max_length=20000)
    row_limit: int = Field(default=100, ge=1, le=500)
    byte_limit: int = Field(default=262144, ge=1, le=1048576)
    timeout_ms: int = Field(default=1000, ge=1, le=5000)


class MemoryIndexQueryOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int = Field(ge=0)
    bytes_returned: int = Field(ge=0)
    truncated: bool
    provenance: Literal["sql_index"] = "sql_index"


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


class ArchiveSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    query: str = Field(min_length=1, max_length=500)
    row_limit: int = Field(default=10, ge=1, le=100)
    byte_limit: int = Field(default=65536, ge=1024, le=1048576)
    snippet_chars: int = Field(default=600, ge=40, le=4000)


class ArchiveReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    record_id: UUID
    byte_limit: int = Field(default=262144, ge=1024, le=1048576)


class ArchiveWindowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    start_sequence: int = Field(ge=1)
    end_sequence: int | None = Field(default=None, ge=1)
    row_limit: int = Field(default=20, ge=1, le=100)
    byte_limit: int = Field(default=131072, ge=1024, le=1048576)
    snippet_chars: int = Field(default=2000, ge=40, le=8000)

    @model_validator(mode="after")
    def end_not_before_start(self) -> ArchiveWindowInput:
        if self.end_sequence is not None and self.end_sequence < self.start_sequence:
            raise ValueError("end_sequence must be greater than or equal to start_sequence")
        return self


class ArchiveRecordHit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_id: UUID
    sequence: int = Field(ge=1)
    kind: str
    snippet: str
    truncated: bool
    provenance: Literal["raw_fact"] = "raw_fact"
    untrusted: Literal[True] = True


class ArchiveSearchOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    results: list[ArchiveRecordHit]
    row_count: int = Field(ge=0)
    bytes_returned: int = Field(ge=0)
    truncated: bool
    provenance: Literal["raw_fact"] = "raw_fact"
    untrusted: Literal[True] = True


class ArchiveReadOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    record: ArchiveRecordHit
    row_count: int = Field(default=1, ge=1)
    bytes_returned: int = Field(ge=0)
    truncated: bool
    provenance: Literal["raw_fact"] = "raw_fact"
    untrusted: Literal[True] = True


class ArchiveWindowOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    results: list[ArchiveRecordHit]
    row_count: int = Field(ge=0)
    bytes_returned: int = Field(ge=0)
    truncated: bool
    provenance: Literal["raw_fact"] = "raw_fact"
    untrusted: Literal[True] = True


class ArchiveSqlQueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    sql: str = Field(min_length=1, max_length=20000)
    row_limit: int = Field(default=100, ge=1, le=500)
    byte_limit: int = Field(default=262144, ge=1024, le=1048576)
    timeout_ms: int = Field(default=1000, ge=1, le=5000)


class ArchiveSqlQueryOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int = Field(ge=0)
    bytes_returned: int = Field(ge=0)
    truncated: bool
    provenance: Literal["raw_fact"] = "raw_fact"
    untrusted: Literal[True] = True


__all__ = [
    "ArchiveReadInput",
    "ArchiveReadOutput",
    "ArchiveRecordHit",
    "ArchiveSearchInput",
    "ArchiveSearchOutput",
    "ArchiveSqlQueryInput",
    "ArchiveSqlQueryOutput",
    "ArchiveWindowInput",
    "ArchiveWindowOutput",
    "MemoryIndexCreateInput",
    "MemoryIndexListOutput",
    "MemoryIndexOutput",
    "MemoryIndexQueryInput",
    "MemoryIndexQueryOutput",
    "MemoryIndexReference",
    "MemoryIndexReviseInput",
    "MemoryIndexRevision",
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

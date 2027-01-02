"""Contracts for runtime-owned memory cards and their panel/event payloads."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sextans.contracts.version import SCHEMA_VERSION


class MemoryCardKind(StrEnum):
    GOAL = "goal"
    HOTSPOT = "hotspot"
    HYPOTHESIS = "hypothesis"
    QUESTION = "question"
    RETRIEVAL_MANUAL = "retrieval_manual"
    SQL_TEMPLATE = "sql_template"
    NOTE = "note"
    BOOKMARK = "bookmark"


class MemoryCardState(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    TOMBSTONED = "tombstoned"


class MemoryCardView(BaseModel):
    """Read-only projection of one session memory card for the context panel."""

    model_config = ConfigDict(extra="forbid")

    card_id: UUID
    tenant_id: UUID
    session_id: UUID
    key: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=1)
    kind: MemoryCardKind
    value: str | None = None
    refs: list[UUID] = Field(default_factory=list, max_length=100)
    tags: list[str] = Field(default_factory=list, max_length=50)
    pinned: bool = False
    state: MemoryCardState = MemoryCardState.ACTIVE
    superseded_by: UUID | None = None
    valid_to: datetime | None = None
    idempotency_key: str | None = None
    author_user_id: UUID
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    actor_role: str = ""
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime
    provenance: Literal["agent_summary"] = "agent_summary"


class MemoryCardListOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    session_id: UUID
    cards: list[MemoryCardView]


class MemoryCardWrittenData(BaseModel):
    """Payload of the ``memory.card.written`` SSE event."""

    tenant_id: str
    card: MemoryCardView
    superseded_card_id: str | None = None


class MemoryCardTombstonedData(BaseModel):
    """Payload of the ``memory.card.tombstoned`` SSE event."""

    tenant_id: str
    card: MemoryCardView
    forgotten_card_id: str | None = None


__all__ = [
    "MemoryCardKind",
    "MemoryCardListOutput",
    "MemoryCardState",
    "MemoryCardTombstonedData",
    "MemoryCardView",
    "MemoryCardWrittenData",
]

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sextans.contracts.memory import HotNoteContent


@dataclass(frozen=True)
class HotNoteSnapshot:
    """One committed current hot-note row, read-only, with version and provenance."""

    version: int
    revision_id: UUID
    content: HotNoteContent
    content_sha256: str
    author_id: UUID | None = None
    created_at: datetime | None = None
    provenance: Literal["agent_summary"] = "agent_summary"

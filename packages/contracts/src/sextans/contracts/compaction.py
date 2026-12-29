from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ManualCompactRequest(BaseModel):
    """Authenticated request to compact one main or teammate execution thread."""

    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    focus: str | None = Field(default=None, max_length=2000)
    teammate_id: UUID | None = None

    model_config = ConfigDict(extra="forbid")

    @property
    def target_thread_id(self) -> str:
        if self.teammate_id is not None:
            return f"teammate:{self.teammate_id}"
        return str(self.session_id)


class ManualCompactResponse(BaseModel):
    """Outcome of one manual compaction request through the shared path."""

    compacted: bool
    projection_id: UUID | None = None
    content_hash: str | None = None
    from_seq: int | None = None
    to_seq: int | None = None
    tail_start_message_id: str | None = None
    trigger_source: Literal["manual"] = "manual"
    focus: str | None = None
    thread_id: str
    actor_kind: str
    actor_id: str
    fallback_view: str | None = None
    algorithm_version: str | None = None

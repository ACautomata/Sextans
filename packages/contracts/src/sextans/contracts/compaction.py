from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class ManualCompactRequest(BaseModel):
    """Authenticated request to compact one main or teammate execution thread."""

    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    focus: str | None = Field(default=None, max_length=2000)
    teammate_id: UUID | None = None
    execution_id: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_target(self) -> ManualCompactRequest:
        if (
            self.teammate_id is not None
            and self.execution_id is not None
            and self.execution_id != f"teammate:{self.teammate_id}"
        ):
            raise ValueError("execution_id does not match teammate_id")
        return self

    @property
    def target_thread_id(self) -> str:
        if self.execution_id:
            return self.execution_id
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

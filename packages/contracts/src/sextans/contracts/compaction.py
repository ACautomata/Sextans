from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ContextUsageData(BaseModel):
    """Payload of the ``context.usage.updated`` SSE event (上下文用量).

    ``tokens`` is the token estimate of the fully assembled prompt (system block
    including the read-only ``<memory_l0>`` block, tool schemas and message
    history) compared with ``input_budget_tokens``. The L0 memory budget is
    never part of this payload.
    """

    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(ge=0, le=10**12)
    input_budget_tokens: int = Field(gt=0, le=10**12)
    trigger_fraction: float = Field(gt=0, le=1)
    tail_fraction: float = Field(gt=0, lt=1)
    actor_kind: Literal["main_assistant", "teammate"] = "main_assistant"
    actor_id: str = "main"

    @model_validator(mode="after")
    def validate_fraction_pair(self) -> ContextUsageData:
        if self.tail_fraction >= self.trigger_fraction:
            raise ValueError("保留比例必须小于压缩阈值")
        return self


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

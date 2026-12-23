from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sextans_contracts.version import SCHEMA_VERSION

TeammateStatus = Literal["created", "executing", "waiting", "completed", "failed", "cancelled"]


class TeammateBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tool_calls: int = Field(default=12, ge=1, le=50)
    timeout_seconds: int = Field(default=300, ge=1, le=900)
    max_context_refs: int = Field(default=20, ge=1, le=50)


class CreateTeammateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    task: str = Field(min_length=1, max_length=4000)
    tools: list[str] = Field(default_factory=list, max_length=20)
    context_refs: list[str] = Field(default_factory=list, max_length=20)
    idempotency_key: str = Field(min_length=1, max_length=200)
    tool_call_id: str = Field(default="", max_length=200)
    budget: TeammateBudget = Field(default_factory=TeammateBudget)


class TeammateView(BaseModel):
    schema_version: str = SCHEMA_VERSION
    id: UUID
    research_task_id: UUID
    actor_id: str
    name: str
    task: str
    status: TeammateStatus
    tools: list[str]
    context_refs: list[str]
    result: str | None = None
    error: dict[str, Any] | None = None
    run_id: str | None = None
    raw_record_refs: list[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class CreateTeammateOutput(BaseModel):
    ok: Literal[True] = True
    pending: Literal[True] = True
    operation_id: str
    correlation_id: str
    idempotency_key: str
    teammate: TeammateView


class TeammateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    research_task_id: UUID
    teammate_id: UUID
    actor_id: str
    tenant_id: UUID
    user_id: UUID
    role: Literal["admin", "member", "viewer"]
    name: str
    task: str
    tools: list[str] = Field(default_factory=list)
    context_refs: list[str] = Field(default_factory=list)
    budget: TeammateBudget
    run_id: str
    request_id: str
    tool_call_id: str = ""


class TeammateCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    research_task_id: UUID
    teammate_id: UUID
    actor_id: str
    tenant_id: UUID
    user_id: UUID
    run_id: str | None = None
    request_id: str


class TeammateSuggestion(BaseModel):
    ok: Literal[True] = True
    suggested: Literal[True] = True
    name: str = Field(min_length=1, max_length=80)
    task: str = Field(min_length=1, max_length=4000)
    reason: str = Field(min_length=1, max_length=1000)
    message: str = "建议已记录；只有主助手可以创建协作者。"


__all__ = [
    "CreateTeammateInput",
    "CreateTeammateOutput",
    "TeammateBudget",
    "TeammateCancelRequest",
    "TeammateRunRequest",
    "TeammateStatus",
    "TeammateSuggestion",
    "TeammateView",
]

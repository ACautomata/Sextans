from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sextans.contracts.goals import GoalSnapshot
from sextans.contracts.version import SCHEMA_VERSION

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
    goal: GoalSnapshot | None = None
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
    team_task_id: UUID | None = None
    mailbox_messages: list[TeamMessageView] = Field(default_factory=list)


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

TeamTaskStatus = Literal[
    "pending", "ready", "executing", "blocked", "completed", "failed", "cancelled"
]


class CreateTeamTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(default="", max_length=8000)
    requires_numerical: bool = False
    assignee_actor_id: str = Field(min_length=1, max_length=100)
    parent_task_id: UUID | None = None
    dependency_ids: list[UUID] = Field(default_factory=list, max_length=50)
    idempotency_key: str = Field(min_length=1, max_length=200)
    tool_call_id: str = Field(default="", max_length=200)


class UpdateTeamTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    status: TeamTaskStatus
    result: str | None = Field(default=None, max_length=16000)
    blocked_reason: str | None = Field(default=None, max_length=4000)
    assignee_actor_id: str | None = Field(default=None, max_length=100)
    record_refs: list[str] = Field(default_factory=list, max_length=50)
    tool_call_id: str = Field(default="", max_length=200)


class TeamTaskView(BaseModel):
    id: UUID
    research_task_id: UUID
    parent_task_id: UUID | None = None
    title: str
    detail: str
    requires_numerical: bool = False
    creator_actor_id: str
    assignee_actor_id: str
    status: TeamTaskStatus
    dependencies: list[UUID] = Field(default_factory=list)
    result: str | None = None
    blocked_reason: str | None = None
    error: dict[str, Any] | None = None
    record_refs: list[str] = Field(default_factory=list)
    version: int = Field(ge=1)
    created_at: str
    updated_at: str


class SendTeamMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    recipient_actor_id: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=16000)
    idempotency_key: str = Field(min_length=1, max_length=200)
    causal_id: str | None = Field(default=None, max_length=200)
    correlation_id: str = Field(min_length=1, max_length=200)
    record_refs: list[str] = Field(default_factory=list, max_length=50)


class TeamMessageView(BaseModel):
    id: UUID
    research_task_id: UUID
    task_id: UUID
    sender_actor_id: str
    recipient_actor_id: str
    content: str
    causal_id: str | None = None
    correlation_id: str
    record_refs: list[str] = Field(default_factory=list)
    created_at: str


class TeamBoardView(BaseModel):
    tasks: list[TeamTaskView]
    messages: list[TeamMessageView]


class TeamAdjustmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=4000)
    task_id: UUID | None = None
    expected_task_version: int | None = Field(default=None, ge=1)
    idempotency_key: str = Field(min_length=1, max_length=200)


__all__ += [
    "CreateTeamTaskInput",
    "SendTeamMessageInput",
    "TeamAdjustmentInput",
    "TeamBoardView",
    "TeamMessageView",
    "TeamTaskStatus",
    "TeamTaskView",
    "UpdateTeamTaskInput",
]

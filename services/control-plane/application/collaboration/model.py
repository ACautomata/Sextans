from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import ActorKind, CreateTeammateInput, TeammateBudget


class CollaborationError(Exception):
    pass


class CollaborationForbidden(CollaborationError):
    pass


class CollaborationConflict(CollaborationError):
    pass


class CollaborationCapacity(CollaborationError):
    pass


@dataclass(frozen=True)
class CollaborationActor:
    kind: str
    id: str
    teammate_id: UUID | None = None

    @property
    def main(self) -> bool:
        return ActorKind.is_main_assistant(self.kind) and self.id == "main"

    @property
    def is_teammate(self) -> bool:
        return ActorKind.is_teammate(self.kind)

    @property
    def is_agent(self) -> bool:
        return ActorKind.is_runtime_actor(self.kind)


@dataclass(frozen=True)
class CollaborationScope:
    tenant_id: UUID
    user_id: UUID
    research_task_id: UUID
    role: str


@dataclass(frozen=True)
class TeammateIdentity:
    id: UUID
    actor_id: str
    scope: CollaborationScope
    idempotency_key: str


@dataclass(frozen=True)
class TeammateAssignment:
    name: str
    task: str
    tools: tuple[str, ...]
    context_refs: tuple[str, ...]
    budget: TeammateBudget


@dataclass(frozen=True)
class TeammateProgress:
    status: str = "created"
    run_id: str | None = None
    result: str | None = None
    error: dict[str, Any] | None = None
    raw_record_refs: tuple[str, ...] = ()
    retired_by_goal: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class Teammate:
    identity: TeammateIdentity
    assignment: TeammateAssignment
    progress: TeammateProgress

    @classmethod
    def create(cls, scope: CollaborationScope, request: CreateTeammateInput) -> Teammate:
        now = datetime.now(UTC)
        teammate_id = Uuid7.new()
        return cls(
            identity=TeammateIdentity(
                id=teammate_id,
                actor_id=f"teammate:{teammate_id}",
                scope=scope,
                idempotency_key=request.idempotency_key,
            ),
            assignment=TeammateAssignment(
                name=request.name.strip(),
                task=request.task.strip(),
                tools=tuple(request.tools),
                context_refs=tuple(request.context_refs),
                budget=request.budget,
            ),
            progress=TeammateProgress(created_at=now, updated_at=now),
        )

    @property
    def terminal(self) -> bool:
        return self.progress.status in {"completed", "failed", "cancelled"}

    def cancel(self, now: datetime, *, retired_by_goal: bool = False) -> Teammate:
        """Cancels a non-terminal teammate; a goal teardown marks the retirement."""
        if self.terminal:
            return self
        return replace(
            self,
            progress=replace(
                self.progress,
                status="cancelled",
                retired_by_goal=retired_by_goal,
                updated_at=now,
            ),
        )

    def start(self, run_id: str, now: datetime) -> Teammate:
        if self.terminal:
            return self
        return replace(
            self,
            progress=replace(self.progress, status="executing", run_id=run_id, updated_at=now),
        )

    def wait(self, now: datetime) -> Teammate:
        if self.terminal:
            return self
        return replace(self, progress=replace(self.progress, status="waiting", updated_at=now))

    def finish(
        self,
        status: str,
        *,
        result: str | None = None,
        error: dict[str, Any] | None = None,
        raw_record_refs: tuple[str, ...] = (),
        now: datetime,
    ) -> Teammate:
        if self.terminal or status not in {"completed", "failed", "cancelled"}:
            return self
        return replace(
            self,
            progress=replace(
                self.progress,
                status=status,
                result=result,
                error=error,
                raw_record_refs=raw_record_refs,
                updated_at=now,
            ),
        )

    def matches(self, request: CreateTeammateInput) -> bool:
        return self.assignment == TeammateAssignment(
            name=request.name.strip(),
            task=request.task.strip(),
            tools=tuple(request.tools),
            context_refs=tuple(request.context_refs),
            budget=request.budget,
        )

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sextans.common import Uuid7
from sextans.contracts import CreateTeamTaskInput, TeamTaskView, UpdateTeamTaskInput

from application.collaboration.model import (
    CollaborationActor,
    CollaborationConflict,
    CollaborationForbidden,
)


@dataclass(frozen=True)
class TeamTask:
    view: TeamTaskView

    @classmethod
    def create(cls, scope, actor_id: str, request: CreateTeamTaskInput) -> TeamTask:
        now = datetime.now(UTC).isoformat()
        return cls(
            TeamTaskView(
                id=Uuid7.new(),
                research_task_id=scope.research_task_id,
                parent_task_id=request.parent_task_id,
                title=request.title.strip(),
                detail=request.detail,
                requires_numerical=request.requires_numerical,
                creator_actor_id=actor_id,
                assignee_actor_id=request.assignee_actor_id,
                status="pending",
                dependencies=request.dependency_ids,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )

    def ready(self, dependency_statuses: list[str]) -> TeamTask:
        if self.view.status == "pending" and all(
            status == "completed" for status in dependency_statuses
        ):
            return self._replace(status="ready")
        return self

    def start(self) -> TeamTask:
        if self.view.status != "ready":
            raise CollaborationConflict("only ready work can start executing")
        return self._replace(status="executing")

    def update(self, actor: CollaborationActor, request: UpdateTeamTaskInput) -> TeamTask:
        if not actor.main and actor.id != self.view.assignee_actor_id:
            raise CollaborationForbidden("only the assignee can advance a task")
        if request.expected_version != self.view.version:
            raise CollaborationConflict("task version conflict")
        if request.assignee_actor_id is not None:
            if not actor.main or self.view.status not in {
                "failed",
                "cancelled",
                "blocked",
                "pending",
            }:
                raise CollaborationConflict("only uncompleted work can be reassigned")
            return self._replace(status="pending", assignee_actor_id=request.assignee_actor_id)
        if self.view.status in {"completed", "failed", "cancelled"}:
            raise CollaborationConflict("a terminal task cannot be advanced")
        allowed = {"executing", "blocked", "completed", "failed"}
        if actor.main:
            allowed.add("cancelled")
        if request.status not in allowed:
            raise CollaborationConflict("invalid task transition")
        if self.view.status == "pending" and request.status != "blocked":
            raise CollaborationConflict("unmet dependencies prevent execution")
        return self._replace(
            status=request.status,
            result=request.result,
            blocked_reason=request.blocked_reason,
            record_refs=request.record_refs,
        )

    def block_dependents(self) -> TeamTask:
        if self.view.status == "pending":
            return self._replace(status="blocked", blocked_reason="a dependency did not complete")
        return self

    def _replace(self, **changes) -> TeamTask:
        return replace(
            self,
            view=self.view.model_copy(
                update={
                    **changes,
                    "version": self.view.version + 1,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            ),
        )

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sextans.contracts import ActorKind, CreateTeammateInput

from application.collaboration.model import (
    CollaborationForbidden,
    CollaborationScope,
    Teammate,
)
from application.collaboration.repository import (
    CancelTeammateRepository,
    GoalTeammateRepository,
    TeammateRepository,
)


class CreateTeammate:
    def __init__(self, teammates: TeammateRepository) -> None:
        self._teammates = teammates

    def execute(
        self,
        scope: CollaborationScope,
        request: CreateTeammateInput,
        *,
        actor_kind: str,
        allowed_tools: tuple[str, ...] | None = None,
    ) -> Teammate:
        if not ActorKind.is_main_assistant(actor_kind) or scope.role not in {"admin", "member"}:
            raise CollaborationForbidden("only the main assistant with write access may create")
        if len(request.context_refs) > request.budget.max_context_refs:
            raise CollaborationForbidden("context reference budget exceeded")
        return self._teammates.create(scope, request, allowed_tools=allowed_tools)


class ListTeammates:
    def __init__(self, teammates: TeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, scope: CollaborationScope) -> list[Teammate]:
        return self._teammates.list(scope)


class GetTeammate:
    def __init__(self, teammates: TeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, scope: CollaborationScope, teammate_id: UUID) -> Teammate | None:
        return self._teammates.get(scope, teammate_id)


class CancelTeammate:
    def __init__(self, teammates: CancelTeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, scope: CollaborationScope, teammate_id: UUID) -> Teammate | None:
        if scope.role not in {"admin", "member"}:
            raise CollaborationForbidden("a viewer cannot cancel teammates")
        return self._teammates.cancel(scope, teammate_id, datetime.now(UTC))


class RetireGoalTeammates:
    """A goal reaching a terminal state ends every teammate it still owns."""

    def __init__(self, teammates: GoalTeammateRepository) -> None:
        self._teammates = teammates

    def execute(self, goal_id: UUID, now: datetime) -> int:
        retired = 0
        for teammate in self._teammates.for_goal(goal_id):
            ended = teammate.retire(now)
            if ended == teammate:
                continue
            self._teammates.save_retirement(goal_id, ended, now)
            retired += 1
        return retired

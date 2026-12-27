from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sextans.contracts import ActorKind, CreateTeammateInput

from application.collaboration.model import (
    CollaborationForbidden,
    CollaborationScope,
    Teammate,
)
from application.collaboration.repository import CancelTeammateRepository, TeammateRepository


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

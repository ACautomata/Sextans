from __future__ import annotations

from typing import Any
from uuid import UUID

import jwt
from application.collaboration.board_use_case import (
    CreateBoardTask,
    ReadTeamBoard,
    SendBoardMessage,
    UpdateBoardTask,
)
from application.collaboration.model import (
    CollaborationActor,
    CollaborationConflict,
    CollaborationForbidden,
    CollaborationScope,
)
from application.collaboration.use_case import (
    CancelTeammate,
    CreateTeammate,
    GetTeammate,
    ListTeammates,
)
from application.collaboration.user import RequestTeamAdjustment
from application.session.access import SessionAccessGuard
from django.conf import settings
from drf_spectacular.utils import extend_schema
from pydantic import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.common import InternalToken
from sextans.contracts import (
    ActorKind,
    CreateTeammateInput,
    CreateTeamTaskInput,
    ErrorCode,
    SendTeamMessageInput,
    TeamAdjustmentInput,
    UpdateTeamTaskInput,
)

from adapter.db.board_repository import DjangoTeamBoardRepository
from adapter.db.collaboration_repository import DjangoTeammateRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.message_repository import DjangoTeamMessageRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Session, Teammate
from adapter.web.audit import RequestAudit
from adapter.web.errors import ApiErrorResponse
from adapter.web.schemas import (
    TeamAdjustmentRequestSerializer,
    TeamBoardEnvelopeSerializer,
    TeammateEnvelopeSerializer,
    TeammatesEnvelopeSerializer,
)


class TeammatePresenter:
    def view(self, teammate) -> dict[str, Any]:
        return {
            "id": str(teammate.identity.id),
            "research_task_id": str(teammate.identity.scope.research_task_id),
            "actor_id": teammate.identity.actor_id,
            "name": teammate.assignment.name,
            "task": teammate.assignment.task,
            "status": teammate.progress.status,
            "tools": list(teammate.assignment.tools),
            "context_refs": list(teammate.assignment.context_refs),
            "result": teammate.progress.result,
            "error": teammate.progress.error,
            "run_id": teammate.progress.run_id,
            "raw_record_refs": list(teammate.progress.raw_record_refs),
            "created_at": teammate.progress.created_at.isoformat(),
            "updated_at": teammate.progress.updated_at.isoformat(),
        }


TeammateSerializer = TeammatePresenter()


class InternalCollaborationGuard:
    """Authorizes an MCP collaboration token and agent identity for one research task."""

    def __init__(self, task_id: UUID) -> None:
        self._task_id = task_id

    def claims(self, request) -> dict[str, Any]:
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise CollaborationForbidden("missing token")
        try:
            claims = InternalToken.verify(
                authorization.removeprefix("Bearer ").strip(),
                secret=settings.INTERNAL_JWT_SECRET,
                required_scope="mcp:collaboration",
            )
        except jwt.InvalidTokenError as exc:
            raise CollaborationForbidden("invalid token") from exc
        if (
            not claims.get("tenant_id")
            or not claims.get("session_id")
            or claims.get("session_id") != str(self._task_id)
        ):
            raise CollaborationForbidden("missing tenant")
        return claims

    def scope(self, claims: dict[str, Any]) -> CollaborationScope:
        return CollaborationScope(
            tenant_id=UUID(str(claims["tenant_id"])),
            user_id=UUID(str(claims["user_id"])),
            research_task_id=self._task_id,
            role=str(claims.get("role", "viewer")),
        )

    def actor(self, claims: dict[str, Any]) -> CollaborationActor:
        actor_id = str(claims.get("actor_id", ""))
        kind = str(claims.get("actor_kind", ""))
        if ActorKind.is_main_assistant(kind) and actor_id == "main":
            return CollaborationActor(kind, actor_id)
        teammate_id = claims.get("teammate_id")
        if not ActorKind.is_teammate(kind) or actor_id != ActorKind.teammate_actor_id(teammate_id):
            raise CollaborationForbidden("agent identity does not match the service token")
        if (
            not Teammate.objects.using("session")
            .filter(
                id=teammate_id,
                task_id=self._task_id,
                tenant_id=claims.get("tenant_id"),
                user_id=claims.get("user_id"),
                actor_id=actor_id,
            )
            .exists()
        ):
            raise CollaborationForbidden("teammate is outside this research task")
        return CollaborationActor(kind, actor_id, UUID(str(teammate_id)))

    @staticmethod
    def error(request, exc: Exception) -> Response:
        if isinstance(exc, CollaborationForbidden):
            return ApiErrorResponse.build(ErrorCode.FORBIDDEN, str(exc), 403, request)
        if isinstance(exc, CollaborationConflict):
            return ApiErrorResponse.build(ErrorCode.CONFLICT, str(exc), 409, request)
        return ApiErrorResponse.build(
            ErrorCode.INVALID_INPUT, "invalid collaboration request", 400, request
        )


class InternalTeammateCollectionView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            scope = guard.scope(claims)
            data = CreateTeammateInput.model_validate(request.data)
            if scope.role == "admin":
                owner_id = (
                    Session.objects.using("session")
                    .filter(id=task_id)
                    .values_list("user_id", flat=True)
                    .first()
                )
                if owner_id != scope.user_id:
                    raise CollaborationForbidden("admin cannot write another user's research task")
            teammate = CreateTeammate(DjangoTeammateRepository()).execute(
                scope,
                data,
                actor_kind=str(claims.get("actor_kind", "")),
                allowed_tools=tuple(claims.get("allowed_tools") or []) or None,
            )
        except (CollaborationForbidden, CollaborationConflict, ValidationError, ValueError) as exc:
            return guard.error(request, exc)
        return Response(
            {
                "ok": True,
                "pending": True,
                "operation_id": str(teammate.identity.id),
                "correlation_id": data.tool_call_id or data.idempotency_key,
                "idempotency_key": data.idempotency_key,
                "teammate": TeammateSerializer.view(teammate),
            },
            status=202,
        )

    def get(self, request, task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            scope = guard.scope(claims)
            if not ActorKind.is_main_assistant(claims.get("actor_kind")):
                raise CollaborationForbidden(
                    "teammate team view is available to the main assistant"
                )
            rows = ListTeammates(DjangoTeammateRepository()).execute(scope)
        except (CollaborationForbidden, ValueError) as exc:
            return guard.error(request, exc)
        return Response({"teammates": [TeammateSerializer.view(row) for row in rows]})


class InternalTeammateDetailView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, task_id: UUID, teammate_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            scope = guard.scope(claims)
            if not ActorKind.is_main_assistant(claims.get("actor_kind")):
                raise CollaborationForbidden("only the main assistant may inspect a teammate")
            teammate = GetTeammate(DjangoTeammateRepository()).execute(scope, teammate_id)
            if teammate is None:
                raise CollaborationForbidden("teammate is not in the authorized task scope")
        except (CollaborationForbidden, ValueError) as exc:
            return guard.error(request, exc)
        return Response({"teammate": TeammateSerializer.view(teammate)})


class UserTeammateCollectionView(APIView):
    @extend_schema(responses={200: TeammatesEnvelopeSerializer})
    def get(self, request, session_id: UUID):
        session = SessionAccessGuard(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        ).load(request.user, session_id)
        scope = CollaborationScope(
            tenant_id=request.user.tenant_id,
            user_id=request.user.id,
            research_task_id=session.id,
            role=request.user.role,
        )
        teammates = ListTeammates(DjangoTeammateRepository()).execute(scope)
        return Response({"teammates": [TeammateSerializer.view(row) for row in teammates]})


class UserTeammateCancelView(APIView):
    @extend_schema(request=None, responses={202: TeammateEnvelopeSerializer})
    def post(self, request, session_id: UUID, teammate_id: UUID):
        access = SessionAccessGuard(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        )
        session = access.load(request.user, session_id)
        access.require_write(request.user, session)
        session.require_writable()
        scope = CollaborationScope(
            tenant_id=request.user.tenant_id,
            user_id=request.user.id,
            research_task_id=session.id,
            role=request.user.role,
        )
        teammate = CancelTeammate(DjangoTeammateRepository()).execute(scope, teammate_id)
        if teammate is None:
            return ApiErrorResponse.build(ErrorCode.NOT_FOUND, "teammate not found", 404, request)
        return Response({"teammate": TeammateSerializer.view(teammate)}, status=202)


class TeamTaskPresenter:
    def view(self, task) -> dict[str, Any]:
        return task.view.model_dump(mode="json")


TeamTaskSerializer = TeamTaskPresenter()


class InternalTeamTaskCollectionView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            data = CreateTeamTaskInput.model_validate(request.data)
            task = CreateBoardTask(DjangoTeamBoardRepository()).execute(
                guard.scope(claims),
                guard.actor(claims),
                data,
            )
        except (CollaborationForbidden, CollaborationConflict, ValidationError, ValueError) as exc:
            return guard.error(request, exc)
        return Response({"task": TeamTaskSerializer.view(task)}, status=202)

    def get(self, request, task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            tasks = ReadTeamBoard(DjangoTeamBoardRepository()).execute(guard.scope(claims))
        except (CollaborationForbidden, ValueError) as exc:
            return guard.error(request, exc)
        return Response({"tasks": [TeamTaskSerializer.view(task) for task in tasks]})


class InternalTeamTaskDetailView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, task_id: UUID, team_task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            task = ReadTeamBoard(DjangoTeamBoardRepository()).task(
                guard.scope(claims), team_task_id
            )
            if task is None:
                raise CollaborationForbidden("task is outside the authorized research task")
        except (CollaborationForbidden, ValueError) as exc:
            return guard.error(request, exc)
        return Response({"task": TeamTaskSerializer.view(task)})

    def patch(self, request, task_id: UUID, team_task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            data = UpdateTeamTaskInput.model_validate(request.data)
            task = UpdateBoardTask(DjangoTeamBoardRepository()).execute(
                guard.scope(claims),
                guard.actor(claims),
                team_task_id,
                data,
            )
        except (CollaborationForbidden, CollaborationConflict, ValidationError, ValueError) as exc:
            return guard.error(request, exc)
        return Response({"task": TeamTaskSerializer.view(task)})


class InternalTeamMessageCollectionView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            data = SendTeamMessageInput.model_validate(request.data)
            message = SendBoardMessage(DjangoTeamMessageRepository()).execute(
                guard.scope(claims),
                guard.actor(claims),
                data,
            )
        except (CollaborationForbidden, CollaborationConflict, ValidationError, ValueError) as exc:
            return guard.error(request, exc)
        view = message.model_dump(mode="json")
        view["raw_record_refs"] = view["record_refs"]
        return Response({"message": view}, status=202)

    def get(self, request, task_id: UUID):
        guard = InternalCollaborationGuard(task_id)
        try:
            claims = guard.claims(request)
            messages = DjangoTeamMessageRepository().list(guard.scope(claims))
        except (CollaborationForbidden, ValueError) as exc:
            return guard.error(request, exc)
        return Response({"messages": [message.model_dump(mode="json") for message in messages]})


class UserTeamBoardView(APIView):
    @extend_schema(responses={200: TeamBoardEnvelopeSerializer})
    def get(self, request, session_id: UUID):
        session = SessionAccessGuard(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        ).load(request.user, session_id)
        scope = CollaborationScope(
            request.user.tenant_id, request.user.id, session.id, request.user.role
        )
        board = ReadTeamBoard(DjangoTeamBoardRepository()).execute(scope)
        messages = DjangoTeamMessageRepository().list(scope)
        return Response(
            {
                "tasks": [TeamTaskSerializer.view(task) for task in board],
                "messages": [message.model_dump(mode="json") for message in messages],
            }
        )


class UserTeamAdjustmentView(APIView):
    @extend_schema(request=TeamAdjustmentRequestSerializer, responses={202: None})
    def post(self, request, session_id: UUID):
        access = SessionAccessGuard(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        )
        session = access.load(request.user, session_id)
        access.require_write(request.user, session)
        session.require_writable()
        scope = CollaborationScope(
            request.user.tenant_id, request.user.id, session.id, request.user.role
        )
        try:
            RequestTeamAdjustment(
                DjangoEventRepository(), DjangoTeamBoardRepository()
            ).execute(scope, TeamAdjustmentInput.model_validate(request.data))
        except (CollaborationForbidden, CollaborationConflict, ValidationError) as exc:
            return InternalCollaborationGuard.error(request, exc)
        return Response({"accepted": True}, status=202)

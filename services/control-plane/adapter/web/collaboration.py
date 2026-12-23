from __future__ import annotations

from typing import Any
from uuid import UUID

import jwt
from application.collaboration.model import (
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
from application.session.access import SessionAccessGuard
from django.conf import settings
from drf_spectacular.utils import extend_schema
from pydantic import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans_common import InternalToken
from sextans_contracts import CreateTeammateInput, ErrorCode

from adapter.db.collaboration_repository import DjangoTeammateRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Session
from adapter.web.audit import RequestAudit
from adapter.web.errors import ApiErrorResponse
from adapter.web.schemas import TeammateEnvelopeSerializer, TeammatesEnvelopeSerializer


class TeammateSerializer:
    @staticmethod
    def view(teammate) -> dict[str, Any]:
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


class InternalCollaborationView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @staticmethod
    def claims(request, task_id: UUID) -> dict[str, Any]:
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
            or claims.get("session_id") != str(task_id)
        ):
            raise CollaborationForbidden("missing tenant")
        return claims

    @staticmethod
    def scope(claims: dict[str, Any], task_id: UUID) -> CollaborationScope:
        return CollaborationScope(
            tenant_id=UUID(str(claims["tenant_id"])),
            user_id=UUID(str(claims["user_id"])),
            research_task_id=task_id,
            role=str(claims.get("role", "viewer")),
        )

    @staticmethod
    def error(request, exc: Exception) -> Response:
        if isinstance(exc, CollaborationForbidden):
            return ApiErrorResponse.build(ErrorCode.FORBIDDEN, str(exc), 403, request)
        if isinstance(exc, CollaborationConflict):
            return ApiErrorResponse.build(ErrorCode.CONFLICT, str(exc), 409, request)
        return ApiErrorResponse.build(
            ErrorCode.INVALID_INPUT, "invalid collaboration request", 400, request
        )


class InternalTeammateCollectionView(InternalCollaborationView):
    def post(self, request, task_id: UUID):
        try:
            claims = self.claims(request, task_id)
            scope = self.scope(claims, task_id)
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
            return self.error(request, exc)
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
        try:
            claims = self.claims(request, task_id)
            scope = self.scope(claims, task_id)
            if claims.get("actor_kind") != "main_assistant":
                raise CollaborationForbidden(
                    "teammate team view is available to the main assistant"
                )
            rows = ListTeammates(DjangoTeammateRepository()).execute(scope)
        except (CollaborationForbidden, ValueError) as exc:
            return self.error(request, exc)
        return Response({"teammates": [TeammateSerializer.view(row) for row in rows]})


class InternalTeammateDetailView(InternalCollaborationView):
    def get(self, request, task_id: UUID, teammate_id: UUID):
        try:
            claims = self.claims(request, task_id)
            scope = self.scope(claims, task_id)
            if claims.get("actor_kind") != "main_assistant":
                raise CollaborationForbidden("only the main assistant may inspect a teammate")
            teammate = GetTeammate(DjangoTeammateRepository()).execute(scope, teammate_id)
            if teammate is None:
                raise CollaborationForbidden("teammate is not in the authorized task scope")
        except (CollaborationForbidden, ValueError) as exc:
            return self.error(request, exc)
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

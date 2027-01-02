from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

import jwt
from application.compaction.model import CompactionSetting
from application.compaction.use_case import ReadCompactionSetting
from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.common import InternalToken
from sextans.contracts import ContextUsageData, ErrorCode, SSEEventType

from adapter.db.repositories import DjangoCompactionSettingRepository
from adapter.db.session.models import Session
from adapter.events.session_stream import SessionReplayEventPublisher
from adapter.web.errors import ApiErrorResponse

REPORTED_FIELDS = frozenset({"tokens", "input_budget_tokens"})
ACTOR_KINDS = frozenset({"main_assistant", "teammate"})


class ContextUsageReportSerializer(serializers.Serializer):
    tokens = serializers.IntegerField(min_value=0, max_value=10**12)
    input_budget_tokens = serializers.IntegerField(min_value=1, max_value=10**12)


class InternalContextUsageView(APIView):
    """Runtime context-usage report intake; records it and pushes a session SSE event."""

    SCOPE = "runtime:context-usage"
    anonymous_allowed = True
    authentication_classes = ()
    permission_classes = ()

    @extend_schema(exclude=True)
    def post(self, request, task_id: UUID):
        claims = self.verify(request)
        if claims is None:
            return ApiErrorResponse.build(
                ErrorCode.UNAUTHENTICATED, "invalid token", 401, request
            )
        try:
            tenant_id = UUID(str(claims["tenant_id"]))
            user_id = UUID(str(claims["user_id"]))
        except (KeyError, ValueError):
            return ApiErrorResponse.build(
                ErrorCode.UNAUTHENTICATED, "invalid token", 401, request
            )
        if str(claims.get("session_id") or "") != str(task_id):
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "session scope mismatch", 403, request
            )
        actor_kind = str(claims.get("actor_kind") or "main_assistant")
        actor_id = str(claims.get("actor_id") or "main")
        if actor_kind not in ACTOR_KINDS:
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "actor kind not allowed", 403, request
            )
        owned = Session.objects.using("session").filter(
            pk=task_id, tenant_id=tenant_id, user_id=user_id
        ).exists()
        if not owned:
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "task not authorized", 403, request
            )
        payload = self.report_payload(request)
        if payload is None:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "只支持上报上下文用量与输入预算", 400, request
            )
        serializer = ContextUsageReportSerializer(data=payload)
        if not serializer.is_valid():
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "上下文用量上报格式不正确", 400, request
            )
        setting = ReadCompactionSetting(DjangoCompactionSettingRepository()).execute(
            tenant_id=tenant_id, user_id=user_id
        )
        event = self.publish(
            task_id=task_id,
            setting=setting,
            actor_kind=actor_kind,
            actor_id=actor_id,
            tokens=serializer.validated_data["tokens"],
            input_budget_tokens=serializer.validated_data["input_budget_tokens"],
        )
        return Response({"accepted": True, "event_id": event.id}, status=status.HTTP_202_ACCEPTED)

    @staticmethod
    def verify(request) -> dict | None:
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            return None
        try:
            return InternalToken.verify(
                authorization.removeprefix("Bearer ").strip(),
                secret=settings.INTERNAL_JWT_SECRET,
                required_scope=InternalContextUsageView.SCOPE,
            )
        except jwt.InvalidTokenError:
            return None

    @staticmethod
    def report_payload(request) -> Mapping | None:
        if not isinstance(request.data, Mapping):
            return None
        if set(request.data) - REPORTED_FIELDS:
            return None
        return request.data

    @staticmethod
    def publish(
        *,
        task_id: UUID,
        setting: CompactionSetting,
        actor_kind: str,
        actor_id: str,
        tokens: int,
        input_budget_tokens: int,
    ):
        data = ContextUsageData(
            tokens=tokens,
            input_budget_tokens=input_budget_tokens,
            trigger_fraction=setting.trigger_fraction,
            tail_fraction=setting.tail_fraction,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )
        return SessionReplayEventPublisher().publish(
            session_id=task_id,
            event_type=SSEEventType.CONTEXT_USAGE_UPDATED,
            data=data.model_dump(),
        )

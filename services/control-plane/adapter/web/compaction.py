from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

import jwt
from application.compaction.model import CompactionSetting
from application.compaction.use_case import ReadCompactionSetting, SaveCompactionSetting
from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.common import InternalToken
from sextans.contracts import ErrorCode

from adapter.db.repositories import DjangoCompactionSettingRepository, DjangoUserRepository
from adapter.web.errors import ApiErrorResponse
from adapter.web.serializers import ApiSerializer


class CompactionSettingsSerializer(serializers.Serializer):
    trigger_fraction = serializers.FloatField(
        help_text="压缩阈值：上下文用量达到输入预算的该比例时触发自动压缩"
    )
    tail_fraction = serializers.FloatField(
        help_text="保留比例：自动压缩后按输入预算保留最新消息尾部的比例"
    )
    default_trigger_fraction = serializers.FloatField(help_text="系统默认压缩阈值")
    default_tail_fraction = serializers.FloatField(help_text="系统默认保留比例")
    output_reserve_tokens = serializers.IntegerField(
        help_text="输出预留 token，系统配置，只读"
    )
    input_budget_tokens = serializers.IntegerField(
        help_text="输入预算 token = 上下文窗口 − 输出预留，系统配置，只读"
    )
    context_window_tokens = serializers.IntegerField(
        help_text="模型上下文窗口 token，系统配置，只读"
    )
    updated_at = serializers.DateTimeField(allow_null=True)


class CompactionSettingsEnvelopeSerializer(serializers.Serializer):
    compaction_settings = CompactionSettingsSerializer()


class CompactionSettingsUpdateSerializer(serializers.Serializer):
    trigger_fraction = serializers.FloatField(
        help_text="压缩阈值，满足 0 < 保留比例 < 压缩阈值 ≤ 1"
    )
    tail_fraction = serializers.FloatField(
        help_text="保留比例，满足 0 < 保留比例 < 压缩阈值"
    )


class CompactionSettingsView(APIView):
    """The signed-in user's own compaction setting, shared by all their research tasks."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses=CompactionSettingsEnvelopeSerializer)
    def get(self, request):
        setting = ReadCompactionSetting(DjangoCompactionSettingRepository()).execute(
            tenant_id=request.user.tenant_id, user_id=request.user.id
        )
        return self.respond(setting)

    @extend_schema(
        request=CompactionSettingsUpdateSerializer,
        responses=CompactionSettingsEnvelopeSerializer,
    )
    def put(self, request):
        if not isinstance(request.data, Mapping):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "请求体必须是对象", 400, request
            )
        setting = SaveCompactionSetting(DjangoCompactionSettingRepository()).execute(
            tenant_id=request.user.tenant_id, user_id=request.user.id, payload=request.data
        )
        return self.respond(setting)

    @staticmethod
    def respond(setting: CompactionSetting) -> Response:
        return Response(
            {
                "compaction_settings": ApiSerializer.compaction_settings(
                    setting, settings.CONTEXT_BUDGET
                )
            }
        )


class InternalCompactionSettingsView(APIView):
    """Runtime reader for one user's compaction setting (internal JWT, runtime scope)."""

    SCOPE = "runtime:compaction-settings"
    anonymous_allowed = True
    authentication_classes = ()
    permission_classes = ()

    @extend_schema(exclude=True)
    def get(self, request, user_id: UUID):
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            return ApiErrorResponse.build(ErrorCode.UNAUTHENTICATED, "missing token", 401, request)
        try:
            claims = InternalToken.verify(
                authorization.removeprefix("Bearer ").strip(),
                secret=settings.INTERNAL_JWT_SECRET,
                required_scope=self.SCOPE,
            )
        except jwt.InvalidTokenError:
            return ApiErrorResponse.build(ErrorCode.UNAUTHENTICATED, "invalid token", 401, request)
        if str(claims.get("user_id")) != str(user_id):
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "user scope mismatch", 403, request
            )
        try:
            tenant_id = UUID(str(claims["tenant_id"]))
        except (KeyError, ValueError):
            return ApiErrorResponse.build(ErrorCode.UNAUTHENTICATED, "invalid token", 401, request)
        user = DjangoUserRepository().find_by_id(user_id)
        if user is None or user.tenant_id != tenant_id or not user.is_active:
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "user not authorized", 403, request
            )
        setting = ReadCompactionSetting(DjangoCompactionSettingRepository()).execute(
            tenant_id=tenant_id, user_id=user_id
        )
        return CompactionSettingsView.respond(setting)

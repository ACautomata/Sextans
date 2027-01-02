from __future__ import annotations

import logging
from datetime import UTC, datetime
from math import ceil

from application.admin_identity.model import (
    InvalidAdminInput,
    InvalidSetupToken,
    SetupAlreadyCompleted,
    SetupLocked,
    SetupTokenMisconfigured,
)
from application.admin_identity.use_case import AdminBootstrapService, AuthenticateAdmin
from application.audit.model import UNKNOWN_TENANT_ID, AuditAction
from application.audit.use_case import ListAuditLogs
from django.conf import settings
from django.middleware.csrf import get_token, rotate_token
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.contracts import ErrorCode

from adapter.db.repositories import (
    DjangoAdminAccountRepository,
    DjangoAdminSetupRepository,
    DjangoAuditRepository,
    DjangoPasswordHasher,
)
from adapter.web.admin_audit_query import AdminAuditLogQueryParser, InvalidAuditLogQuery
from adapter.web.admin_session import AdminSessionManager
from adapter.web.audit import RequestAudit
from adapter.web.auth import CsrfEnforcer
from adapter.web.errors import ApiErrorResponse
from adapter.web.schemas import (
    AdminBootstrapEnvelopeSerializer,
    AdminBootstrapRequestSerializer,
    AdminBootstrapStatusSerializer,
    AdminEnvelopeSerializer,
    AdminLoginRequestSerializer,
    AdminMeEnvelopeSerializer,
    AuditEntriesEnvelopeSerializer,
    ErrorResponseSerializer,
)
from adapter.web.serializers import ApiSerializer

logger = logging.getLogger(__name__)

RETRY_AFTER_HEADER = OpenApiParameter(
    "Retry-After",
    location=OpenApiParameter.HEADER,
    response=[429],
    description="Delay in seconds or HTTP date, when known. Check the response code for the cause.",
)

AUDIT_LOG_QUERY_PARAMETERS = [
    OpenApiParameter(
        "action", str, OpenApiParameter.QUERY, description="Filter by audit action."
    ),
    OpenApiParameter(
        "resource_type", str, OpenApiParameter.QUERY, description="Filter by resource type."
    ),
    OpenApiParameter(
        "resource_id", str, OpenApiParameter.QUERY, description="Filter by resource identifier."
    ),
    OpenApiParameter(
        "outcome", str, OpenApiParameter.QUERY, description="Filter by outcome."
    ),
    OpenApiParameter(
        "from",
        str,
        OpenApiParameter.QUERY,
        description="Include entries created at or after this ISO 8601 timestamp.",
    ),
    OpenApiParameter(
        "to",
        str,
        OpenApiParameter.QUERY,
        description="Include entries created at or before this ISO 8601 timestamp.",
    ),
    OpenApiParameter(
        "limit", int, OpenApiParameter.QUERY, description="Maximum entries to return (1-200)."
    ),
    OpenApiParameter(
        "offset", int, OpenApiParameter.QUERY, description="Number of entries to skip."
    ),
]


class AdminBootstrapServiceFactory:
    def __init__(self, request) -> None:
        self._request = request

    def build(self) -> AdminBootstrapService:
        return AdminBootstrapService(
            DjangoAdminAccountRepository(),
            DjangoAdminSetupRepository(),
            DjangoPasswordHasher(),
            operator_token=settings.ADMIN_SETUP_TOKEN,
            audit=RequestAudit.recorder_of(self._request),
        )


class AdminLoginView(APIView):
    admin_view = True
    admin_anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        request=AdminLoginRequestSerializer,
        parameters=[RETRY_AFTER_HEADER],
        responses={
            200: AdminEnvelopeSerializer,
            400: ErrorResponseSerializer,
            401: ErrorResponseSerializer,
            429: ErrorResponseSerializer,
        },
    )
    def post(self, request):
        CsrfEnforcer.enforce(request)
        username = request.data.get("username")
        password = request.data.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "username and password are required", 400, request
            )
        admin = AuthenticateAdmin(
            DjangoAdminAccountRepository(),
            DjangoPasswordHasher(),
            audit=RequestAudit.recorder_of(request),
        ).execute(username, password, datetime.now(UTC))
        session_key = AdminSessionManager().start(admin)
        rotate_token(request._request)
        response = Response({"admin": ApiSerializer.admin(admin)})
        return AdminSessionManager.attach(response, session_key)


class AdminLogoutView(APIView):
    admin_view = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(request=None, responses={204: None})
    def post(self, request):
        CsrfEnforcer.enforce(request)
        admin = request.admin_account
        request_audit = RequestAudit.of(request)
        if request_audit is not None:
            request_audit.record(
                tenant_id=UNKNOWN_TENANT_ID,
                actor_id=admin.id,
                action=AuditAction.LOGOUT,
                resource_type="admin_account",
                resource_id=admin.id,
            )
        AdminSessionManager().end(request)
        response = Response(status=status.HTTP_204_NO_CONTENT)
        return AdminSessionManager.clear(response)


class AdminMeView(APIView):
    admin_view = True
    admin_anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(responses=AdminMeEnvelopeSerializer)
    def get(self, request):
        get_token(request._request)  # ensure csrftoken cookie is set for the SPA
        admin = request.admin_account
        return Response({"admin": ApiSerializer.admin(admin) if admin is not None else None})


class AdminBootstrapView(APIView):
    admin_view = True
    admin_anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(responses=AdminBootstrapStatusSerializer)
    def get(self, request):
        get_token(request._request)
        initialized = AdminBootstrapServiceFactory(request).build().status()
        return Response({"initialized": initialized})

    @extend_schema(
        request=AdminBootstrapRequestSerializer,
        responses={
            201: AdminBootstrapEnvelopeSerializer,
            400: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
            409: ErrorResponseSerializer,
            429: ErrorResponseSerializer,
        },
    )
    def post(self, request):
        CsrfEnforcer.enforce(request)
        data = request.data
        setup_token = data.get("setup_token")
        username = data.get("username")
        password = data.get("password")
        if not all(isinstance(value, str) for value in (setup_token, username, password)):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT,
                "setup_token, username and password are required",
                400,
                request,
            )
        email = data.get("email")
        display_name = data.get("display_name")
        if email is not None and not isinstance(email, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "email must be a string", 400, request
            )
        if display_name is not None and not isinstance(display_name, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "display_name must be a string", 400, request
            )
        try:
            admin = AdminBootstrapServiceFactory(request).build().create(
                setup_token=setup_token,
                username=username,
                password=password,
                email=email,
                display_name=display_name,
                now=datetime.now(UTC),
            )
        except SetupAlreadyCompleted:
            return ApiErrorResponse.build(
                ErrorCode.CONFLICT, "administrator already initialized", 409, request
            )
        except SetupLocked as error:
            response = ApiErrorResponse.build(
                ErrorCode.ACCOUNT_LOCKED,
                "setup token verification is temporarily locked",
                status.HTTP_429_TOO_MANY_REQUESTS,
                request,
            )
            if error.locked_until:
                seconds = ceil((error.locked_until - datetime.now(UTC)).total_seconds())
                if seconds > 0:
                    response["Retry-After"] = str(seconds)
            return response
        except InvalidSetupToken:
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "invalid setup token", 403, request
            )
        except InvalidAdminInput as error:
            return ApiErrorResponse.build(ErrorCode.INVALID_INPUT, str(error), 400, request)
        except SetupTokenMisconfigured as error:
            logger.error("管理员引导配置无效：%s", error)
            return ApiErrorResponse.build(
                ErrorCode.INTERNAL, "administrator bootstrap is misconfigured", 500, request
            )
        session_key = AdminSessionManager().start(admin)
        rotate_token(request._request)
        response = Response(
            {"admin": ApiSerializer.admin(admin)}, status=status.HTTP_201_CREATED
        )
        return AdminSessionManager.attach(response, session_key)


class AdminAuditLogListView(APIView):
    admin_view = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        parameters=AUDIT_LOG_QUERY_PARAMETERS,
        responses=AuditEntriesEnvelopeSerializer,
    )
    def get(self, request):
        admin = request.admin_account
        params = request.query_params
        try:
            query = AdminAuditLogQueryParser().parse(params)
        except InvalidAuditLogQuery as error:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, str(error), 400, request
            )
        entries = ListAuditLogs(DjangoAuditRepository()).execute(admin, query)
        request_audit = RequestAudit.of(request)
        if request_audit is not None:
            request_audit.record(
                tenant_id=UNKNOWN_TENANT_ID,
                actor_id=admin.id,
                action=AuditAction.ADMIN_AUDIT_VIEWED,
                resource_type="audit_log",
                detail={"filters": {k: v for k, v in params.items() if v}},
            )
        return Response({"entries": [ApiSerializer.audit_entry(e) for e in entries]})

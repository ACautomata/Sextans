from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import redis
from application.identity.use_case import AuthenticateUser
from application.session.use_case import (
    CreateSession,
    GetSession,
    ListMessages,
    ListSessions,
    ResumeInterrupt,
    SendMessage,
    SetReviewMode,
    StreamSessionEvents,
)
from django.conf import settings
from django.db import connections
from django.http import StreamingHttpResponse
from django.middleware.csrf import get_token, rotate_token
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans_contracts import ErrorCode

from adapter.db.repositories import (
    DjangoPasswordHasher,
    DjangoSessionRepository,
    DjangoUserRepository,
)
from adapter.events.redis_stream import RedisEventStreamReader
from adapter.runtime.client import HttpAgentRuntimeGateway
from adapter.web.auth import CsrfEnforcer
from adapter.web.errors import ApiErrorResponse
from adapter.web.serializers import ApiSerializer


class HealthzView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"status": "ok"})


class ReadyzView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        checks = {}
        try:
            for alias in ("default", "session"):
                with connections[alias].cursor() as cursor:
                    cursor.execute("SELECT 1")
            checks["postgres"] = "ok"
        except Exception:
            checks["postgres"] = "error"
        try:
            redis.Redis.from_url(settings.REDIS_URL, socket_timeout=2).ping()
            checks["redis"] = "ok"
        except Exception:
            checks["redis"] = "error"
        healthy = all(v == "ok" for v in checks.values())
        return Response(
            {"status": "ok" if healthy else "degraded", "checks": checks},
            status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class AuthMeView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        get_token(request)  # ensure csrftoken cookie is set for the SPA
        user = getattr(request._request, "user", None)
        return Response({"user": ApiSerializer.user(user) if user is not None else None})


class LoginView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        CsrfEnforcer.enforce(request)
        username = request.data.get("username")
        password = request.data.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "username and password are required", 400, request
            )
        use_case = AuthenticateUser(DjangoUserRepository(), DjangoPasswordHasher())
        user = use_case.execute(username, password, datetime.now(UTC))
        session = request._request.session
        session.cycle_key()
        session["user_id"] = str(user.id)
        rotate_token(request._request)
        return Response({"user": ApiSerializer.user(user)})


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        request._request.session.flush()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SessionListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        sessions = ListSessions(DjangoSessionRepository()).execute(request.user)
        return Response({"sessions": [ApiSerializer.session(s) for s in sessions]})

    def post(self, request):
        stage = request.data.get("stage", "molecule")
        title = request.data.get("title")
        if not isinstance(stage, str) or (title is not None and not isinstance(title, str)):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "invalid stage or title", 400, request
            )
        session = CreateSession(DjangoSessionRepository()).execute(
            request.user, stage=stage, title=title
        )
        return Response({"session": ApiSerializer.session(session)}, status=status.HTTP_201_CREATED)


class SessionDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id: UUID):
        session = GetSession(DjangoSessionRepository()).execute(request.user, session_id)
        return Response({"session": ApiSerializer.session(session)})


class MessageListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id: UUID):
        messages = ListMessages(DjangoSessionRepository()).execute(request.user, session_id)
        return Response({"messages": [ApiSerializer.message(m) for m in messages]})

    def post(self, request, session_id: UUID):
        content = request.data.get("content")
        if not isinstance(content, (str, list)):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "content is required", 400, request
            )
        use_case = SendMessage(DjangoSessionRepository(), HttpAgentRuntimeGateway())
        message, run_id = use_case.execute(
            request.user, session_id, content, request.request_id
        )
        return Response(
            {"message": ApiSerializer.message(message), "run_id": run_id},
            status=status.HTTP_202_ACCEPTED,
        )


class SessionReviewModeView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, session_id: UUID):
        mode = request.data.get("mode")
        if not isinstance(mode, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "mode is required", 400, request
            )
        session = SetReviewMode(DjangoSessionRepository()).execute(
            request.user, session_id, mode
        )
        return Response({"session": ApiSerializer.session(session)})


class InterruptResumeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id: UUID, interrupt_id: str):
        idempotency_key = request.headers.get("Idempotency-Key")
        if not idempotency_key:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "Idempotency-Key header is required", 400, request
            )
        action = request.data.get("action")
        args = request.data.get("args")
        if not isinstance(action, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "action is required", 400, request
            )
        use_case = ResumeInterrupt(DjangoSessionRepository(), HttpAgentRuntimeGateway())
        run_id = use_case.execute(
            request.user,
            session_id,
            interrupt_id,
            action,
            args,
            idempotency_key,
            request.request_id,
        )
        return Response({"run_id": run_id}, status=status.HTTP_202_ACCEPTED)


class SessionEventsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id: UUID):
        after = request.headers.get("Last-Event-ID") or request.query_params.get("after") or "$"
        use_case = StreamSessionEvents(DjangoSessionRepository(), RedisEventStreamReader())
        events = use_case.execute(request.user, session_id, after)

        async def event_stream():
            async for item in events:
                if item is None:
                    yield ": keepalive\n\n"
                    continue
                entry_id, event = item
                yield f"id: {entry_id}\ndata: {event.model_dump_json()}\n\n"

        response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


@extend_schema(exclude=True)
class OpenAPIView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        from drf_spectacular.generators import SchemaGenerator

        schema = SchemaGenerator().get_schema(request=request, public=True)
        return Response(schema)

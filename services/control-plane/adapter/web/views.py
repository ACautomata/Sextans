from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import jwt
from application.archive.access import RuntimeActor
from application.archive.exceptions import RawArchiveActorForbidden
from application.archive.use_case import ReadRawArchive
from application.artifact.export import (
    DownloadArtifactExport,
    ExportArtifact,
    ExportFormat,
    PlanRendererRegistry,
)
from application.artifact.use_case import DecideArtifact, ListArtifacts
from application.audit.model import AUDIT_OUTCOMES, AuditAction, AuditQuery
from application.audit.use_case import ListAuditLogs
from application.events.model import EventInput
from application.events.use_case import ReceiveEvent
from application.handoff.use_case import (
    ConfirmHandoff,
    CreateHandoffDraft,
    GetHandoffContext,
    ListHandoffs,
    RetryHandoffInitialization,
)
from application.hotnote.use_case import ReadHotNote
from application.identity.oidc import (
    CompleteOidcLogin,
    OidcAccountNotLinked,
    OidcProviderError,
    OidcStateMismatch,
    OidcTokenInvalid,
    StartOidcLogin,
)
from application.identity.use_case import AuthenticateUser
from application.index.use_case import ListMemoryIndexes
from application.session.access import SessionAccessGuard
from application.session.use_case import (
    ArchiveSession,
    CompactSessionContext,
    CreateSession,
    GetLineage,
    GetSession,
    ListMessages,
    ListPendingConfirmations,
    ListSessions,
    ResumeInterrupt,
    SendMessage,
    SetReviewMode,
    StopRun,
    StreamSessionEvents,
)
from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse, StreamingHttpResponse
from django.middleware.csrf import get_token, rotate_token
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.common import InternalToken
from sextans.contracts import ErrorCode, EventEnvelope

from adapter.db.archive.repository import DjangoRawArchiveRepository
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.confirmation_repository import DjangoConfirmationRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.handoff_repository import (
    DjangoHandoffRepository,
    DjangoOutboxRepository,
)
from adapter.db.hotnote.repository import DjangoHotNoteReadRepository
from adapter.db.index.repository import DjangoMemoryIndexReadRepository
from adapter.db.repositories import (
    DjangoAuditRepository,
    DjangoPasswordHasher,
    DjangoSessionRepository,
    DjangoUserRepository,
)
from adapter.db.session.models import Session
from adapter.events.redis_stream import RedisEventStreamReader
from adapter.export.docx_renderer import DocxPlanRenderer
from adapter.export.pdf_renderer import PdfPlanRenderer
from adapter.identity.oidc_client import OidcClientFactory, OidcSettings
from adapter.runtime.client import HttpAgentRuntimeGateway
from adapter.storage.minio import MinioArtifactStore
from adapter.web.audit import RequestAudit
from adapter.web.auth import CsrfEnforcer, DomainSessionAuthentication
from adapter.web.errors import ApiErrorResponse
from adapter.web.goal_messages import GoalMessages
from adapter.web.health import ReadinessProbe
from adapter.web.metrics import ControlPlaneMetrics
from adapter.web.renderers import EventStreamRenderer
from adapter.web.schemas import (
    ArtifactDecisionRequestSerializer,
    ArtifactEnvelopeSerializer,
    ArtifactExportEnvelopeSerializer,
    ArtifactExportRequestSerializer,
    ArtifactsEnvelopeSerializer,
    AuditEntriesEnvelopeSerializer,
    AuthMeEnvelopeSerializer,
    CancelledEnvelopeSerializer,
    CreateSessionRequestSerializer,
    ErrorResponseSerializer,
    HandoffConfirmEnvelopeSerializer,
    HandoffConfirmRequestSerializer,
    HandoffContextEnvelopeSerializer,
    HandoffDraftRequestSerializer,
    HandoffEnvelopeSerializer,
    HandoffsEnvelopeSerializer,
    HealthSerializer,
    HotNoteEnvelopeSerializer,
    HotNoteHistoryEnvelopeSerializer,
    InterruptResumeRequestSerializer,
    LineageEnvelopeSerializer,
    LoginEnvelopeSerializer,
    LoginRequestSerializer,
    ManualCompactRequestSerializer,
    ManualCompactResponseSerializer,
    MemoryIndexListEnvelopeSerializer,
    MessageEnvelopeSerializer,
    MessagesEnvelopeSerializer,
    PendingConfirmationsEnvelopeSerializer,
    RawArchiveAnomaliesEnvelopeSerializer,
    RawArchiveRecordEnvelopeSerializer,
    RawArchiveRecordsEnvelopeSerializer,
    ResearchTaskEventRequestSerializer,
    ReviewModeRequestSerializer,
    RunIdEnvelopeSerializer,
    SendMessageRequestSerializer,
    SessionEnvelopeSerializer,
    SessionsEnvelopeSerializer,
)
from adapter.web.serializers import ApiSerializer

RETRY_AFTER_HEADER = OpenApiParameter(
    "Retry-After",
    location=OpenApiParameter.HEADER,
    response=[429],
    description="Delay in seconds or HTTP date, when known. Check the response code for the cause.",
)


class HealthzView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(responses=HealthSerializer)
    def get(self, request):
        return Response({"status": "ok"})


class ReadyzView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(responses=HealthSerializer)
    def get(self, request):
        checks = ReadinessProbe.checks()
        healthy = all(v == "ok" for v in checks.values())
        return Response(
            {"status": "ok" if healthy else "degraded", "checks": checks},
            status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class MetricsView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(responses={(200, "text/plain"): OpenApiTypes.STR})
    def get(self, request):
        metrics = ControlPlaneMetrics.service()
        return HttpResponse(metrics.render(), content_type=metrics.content_type)


class AuthMeView(APIView):
    anonymous_allowed = True
    authentication_classes = [DomainSessionAuthentication]
    permission_classes = [AllowAny]

    @extend_schema(responses=AuthMeEnvelopeSerializer)
    def get(self, request):
        get_token(request)  # ensure csrftoken cookie is set for the SPA
        user = request.user
        return Response({"user": ApiSerializer.user(user) if user is not None else None})


class LoginView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        request=LoginRequestSerializer,
        parameters=[RETRY_AFTER_HEADER],
        responses={
            200: LoginEnvelopeSerializer,
            400: ErrorResponseSerializer,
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
        use_case = AuthenticateUser(
            DjangoUserRepository(), DjangoPasswordHasher(), audit=RequestAudit.recorder_of(request)
        )
        user = use_case.execute(username, password, datetime.now(UTC))
        session = request._request.session
        session.cycle_key()
        session["user_id"] = str(user.id)
        rotate_token(request._request)
        return Response({"user": ApiSerializer.user(user)})


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]
    write_roles = ("admin", "member", "viewer")

    @extend_schema(request=None, responses={204: None})
    def post(self, request):
        request_audit = RequestAudit.of(request)
        if request_audit is not None:
            request_audit.record(
                tenant_id=request.user.tenant_id,
                actor_id=request.user.id,
                action=AuditAction.LOGOUT,
                resource_type="user",
                resource_id=request.user.id,
            )
        request._request.session.flush()
        return Response(status=status.HTTP_204_NO_CONTENT)


class OidcLoginView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        config = OidcSettings.load()
        if not config.enabled:
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, "OIDC is not configured", 404, request
            )
        try:
            auth_request = StartOidcLogin(config, OidcClientFactory.create()).execute()
        except Exception:
            return ApiErrorResponse.build(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "identity provider unavailable",
                502,
                request,
            )
        session = request._request.session
        session["oidc_state"] = auth_request.state
        session["oidc_nonce"] = auth_request.nonce
        session["oidc_code_verifier"] = auth_request.code_verifier
        return HttpResponseRedirect(auth_request.authorization_url)


class OidcCallbackView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        parameters=[RETRY_AFTER_HEADER], responses={302: None, 429: ErrorResponseSerializer}
    )
    def get(self, request):
        config = OidcSettings.load()
        if not config.enabled:
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, "OIDC is not configured", 404, request
            )
        session = request._request.session
        expected_state = session.pop("oidc_state", None)
        expected_nonce = session.pop("oidc_nonce", None)
        code_verifier = session.pop("oidc_code_verifier", None)
        if request.query_params.get("error"):
            return ApiErrorResponse.build(
                ErrorCode.UNAUTHENTICATED, "identity provider rejected login", 401, request
            )
        code = request.query_params.get("code")
        state = request.query_params.get("state")
        if not code or not state or not expected_state or not code_verifier:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "invalid OIDC callback", 400, request
            )
        use_case = CompleteOidcLogin(
            DjangoUserRepository(),
            OidcClientFactory.create(),
            config,
            audit=RequestAudit.recorder_of(request),
        )
        try:
            user = use_case.execute(
                code=code,
                state=state,
                expected_state=expected_state,
                expected_nonce=expected_nonce,
                code_verifier=code_verifier,
                now=datetime.now(UTC),
            )
        except OidcStateMismatch:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "invalid OIDC state", 400, request
            )
        except OidcAccountNotLinked:
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "account is not linked", 403, request
            )
        except (OidcProviderError, OidcTokenInvalid):
            return ApiErrorResponse.build(
                ErrorCode.UNAUTHENTICATED, "OIDC login failed", 401, request
            )
        session.cycle_key()
        session["user_id"] = str(user.id)
        rotate_token(request._request)
        return HttpResponseRedirect(config.post_login_redirect)


class ResearchTaskEventView(APIView):
    """Authenticated MCP facts enter durable storage before any wake is scheduled."""

    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(request=ResearchTaskEventRequestSerializer, responses={202: None})
    def post(self, request, task_id: UUID):
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            return ApiErrorResponse.build(ErrorCode.UNAUTHENTICATED, "missing token", 401, request)
        try:
            claims = InternalToken.verify(
                authorization.removeprefix("Bearer ").strip(),
                secret=settings.INTERNAL_JWT_SECRET,
                required_scope="research_task:event",
            )
        except jwt.InvalidTokenError:
            return ApiErrorResponse.build(ErrorCode.UNAUTHENTICATED, "invalid token", 401, request)
        serializer = ResearchTaskEventRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        data.pop("sequence", None)
        try:
            event = EventEnvelope.model_validate({**data, "sequence": 1})
        except ValueError:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "invalid event envelope", 400, request
            )
        if event.research_task_id != task_id or event.type not in {
            "mcp.operation.completed",
            "mcp.operation.failed",
        }:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "event does not match this research task", 400, request
            )
        task = Session.objects.using("session").filter(id=task_id).first()
        bound_identity = task is not None and (
            claims.get("actor_kind", event.actor.kind) == event.actor.kind
            and claims.get("actor_id", event.actor.id) == event.actor.id
            and str(claims.get("session_id") or task_id) == str(task_id)
            and str(claims["tenant_id"]) == str(task.tenant_id)
            and str(claims["user_id"]) == str(task.user_id)
        )
        if task is None or not bound_identity:
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "event identity does not match token or task", 403, request
            )
        received = ReceiveEvent(DjangoEventRepository()).execute(
            EventInput(
                research_task_id=event.research_task_id,
                actor_kind=event.actor.kind,
                actor_id=event.actor.id,
                type=event.type,
                correlation_id=event.correlation_id,
                causal_id=event.causal_id,
                occurred_at=event.occurred_at,
                event_id=event.event_id,
                payload=event.payload,
            )
        )
        return Response(
            {
                "receipt": {
                    "event_id": received.event.event_id,
                    "research_task_id": str(received.event.research_task_id),
                    "sequence": received.event.sequence,
                    "duplicate": received.duplicate,
                },
            },
            status=status.HTTP_202_ACCEPTED,
        )


class SessionListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[RETRY_AFTER_HEADER],
        responses={
            200: SessionsEnvelopeSerializer,
            401: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
            429: ErrorResponseSerializer,
        }
    )
    def get(self, request):
        sessions = ListSessions(DjangoSessionRepository()).execute(request.user)
        return Response({"sessions": [ApiSerializer.session(s) for s in sessions]})

    @extend_schema(
        request=CreateSessionRequestSerializer,
        parameters=[RETRY_AFTER_HEADER],
        responses={
            201: SessionEnvelopeSerializer,
            400: ErrorResponseSerializer,
            401: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
            429: ErrorResponseSerializer,
        },
    )
    def post(self, request):
        stage = request.data.get("stage")
        title = request.data.get("title")
        if (
            stage is not None
            and not isinstance(stage, str)
            or (title is not None and not isinstance(title, str))
        ):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "invalid stage or title", 400, request
            )
        session = CreateSession(
            DjangoSessionRepository(),
            audit=RequestAudit.recorder_of(request),
            max_title_length=settings.MAX_SESSION_TITLE_LENGTH,
        ).execute(request.user, stage=stage, title=title)
        return Response({"session": ApiSerializer.session(session)}, status=status.HTTP_201_CREATED)


class SessionLineageView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=LineageEnvelopeSerializer)
    def get(self, request):
        sessions = GetLineage(DjangoSessionRepository()).execute(request.user)
        return Response({"roots": ApiSerializer.lineage(sessions)})


class SessionDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=SessionEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        session = GetSession(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        ).execute(request.user, session_id)
        return Response({"session": ApiSerializer.session(session)})


class SessionPendingConfirmationsView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: PendingConfirmationsEnvelopeSerializer})
    def get(self, request, session_id: UUID):
        confirmations = ListPendingConfirmations(
            SessionAccessGuard(
                DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
            ),
            DjangoConfirmationRepository(),
        ).execute(request.user, session_id)
        return Response(
            {
                "confirmations": [
                    {
                        "confirmation_id": str(item.id),
                        "interrupt_id": item.interrupt_id,
                        "run_id": item.run_id,
                        "actor_kind": item.actor_kind,
                        "actor_id": item.actor_id,
                        "version": item.version,
                        "reviews": list(item.reviews),
                    }
                    for item in confirmations
                ]
            }
        )


class SessionArchiveView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses=SessionEnvelopeSerializer)
    def post(self, request, session_id: UUID):
        session = ArchiveSession(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        ).execute(request.user, session_id)
        return Response({"session": ApiSerializer.session(session)})


class SessionHotNoteView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=HotNoteEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        result = ReadHotNote(
            SessionAccessGuard(DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)),
            DjangoHotNoteReadRepository(),
        ).current(request.user, session_id)
        return Response(result.model_dump(mode="json"))


class SessionHotNoteHistoryView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=HotNoteHistoryEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        result = ReadHotNote(
            SessionAccessGuard(DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)),
            DjangoHotNoteReadRepository(),
        ).history(request.user, session_id)
        return Response(result.model_dump(mode="json"))


class SessionMemoryIndexListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=MemoryIndexListEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        result = ListMemoryIndexes(
            SessionAccessGuard(DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)),
            DjangoMemoryIndexReadRepository(),
        ).execute(request.user, session_id)
        return Response(result.model_dump(mode="json"))


class InternalRawArchiveRecordView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, session_id: UUID, record_id: UUID):
        try:
            claims = InternalToken.verify(
                request.headers.get("Authorization", "").removeprefix("Bearer ").strip(),
                secret=settings.INTERNAL_JWT_SECRET,
                required_scope="raw_archive:read",
            )
            if UUID(claims["session_id"]) != session_id:
                return ApiErrorResponse.build(
                    ErrorCode.FORBIDDEN, "task scope mismatch", 403, request
                )
            user = DjangoUserRepository().find_by_id(UUID(claims["user_id"]))
            if user is None or user.tenant_id != UUID(claims["tenant_id"]) or not user.is_active:
                return ApiErrorResponse.build(
                    ErrorCode.FORBIDDEN, "user not authorized", 403, request
                )
            teammate_id = UUID(str(claims["teammate_id"])) if claims.get("teammate_id") else None
            actor = RuntimeActor(
                kind=str(claims.get("actor_kind", "")),
                id=str(claims.get("actor_id", "")),
                teammate_id=teammate_id,
            )
            record = ReadRawArchive(
                SessionAccessGuard(DjangoSessionRepository()), DjangoRawArchiveRepository()
            ).get_for_runtime_actor(user, session_id, record_id, actor)
        except RawArchiveActorForbidden:
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "raw record is outside the actor scope", 403, request
            )
        except (jwt.InvalidTokenError, KeyError, ValueError):
            return ApiErrorResponse.build(ErrorCode.UNAUTHENTICATED, "invalid token", 401, request)
        return JsonResponse(
            {
                "record_id": str(record.id),
                "sequence": record.sequence,
                "sha256": record.sha256,
                "content": record.payload_text,
                "integrity": record.integrity,
                "provenance": "raw_fact",
            }
        )


class SessionRawArchiveListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=RawArchiveRecordsEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        use_case = ReadRawArchive(
            SessionAccessGuard(DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)),
            DjangoRawArchiveRepository(),
        )
        return Response(
            {
                "records": [
                    ApiSerializer.raw_archive_record(record)
                    for record in use_case.list(request.user, session_id)
                ],
                "status": ApiSerializer.raw_archive_status(
                    use_case.status(request.user, session_id)
                ),
            }
        )


class SessionRawArchiveReconciliationView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=RawArchiveAnomaliesEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        anomalies = ReadRawArchive(
            SessionAccessGuard(DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)),
            DjangoRawArchiveRepository(),
        ).reconcile(request.user, session_id)
        return Response(
            {"anomalies": [ApiSerializer.raw_archive_anomaly(item) for item in anomalies]}
        )


class RawArchiveRecordLookup:
    """Loads one authorized raw archive record for a session reader."""

    def __init__(self, request) -> None:
        self._request = request
        self._use_case = ReadRawArchive(
            SessionAccessGuard(
                DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
            ),
            DjangoRawArchiveRepository(),
        )

    def read(self, session_id: UUID, record_id: UUID):
        return self._use_case.get(self._request.user, session_id, record_id)


class SessionRawArchiveDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=RawArchiveRecordEnvelopeSerializer)
    def get(self, request, session_id: UUID, record_id: UUID):
        record = RawArchiveRecordLookup(request).read(session_id, record_id)
        return Response({"record": ApiSerializer.raw_archive_record(record)})


class SessionRawArchiveBytesView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={(200, "application/json"): OpenApiTypes.BINARY})
    def get(self, request, session_id: UUID, record_id: UUID):
        record = RawArchiveRecordLookup(request).read(session_id, record_id)
        return HttpResponse(record.payload_text.encode("utf-8"), content_type="application/json")


class MessageListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=MessagesEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        messages = ListMessages(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        ).execute(request.user, session_id)
        return Response({"messages": [ApiSerializer.message(m) for m in messages]})

    @extend_schema(
        request=SendMessageRequestSerializer,
        parameters=[RETRY_AFTER_HEADER],
        responses={202: MessageEnvelopeSerializer, 429: ErrorResponseSerializer},
    )
    def post(self, request, session_id: UUID):
        content = request.data.get("content")
        if not isinstance(content, (str, list)):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "content is required", 400, request
            )
        key = request.headers.get("Idempotency-Key") or request.request_id
        reply = GoalMessages(request).handle(session_id, content, key)
        if reply:
            return reply
        use_case = SendMessage(
            DjangoSessionRepository(),
            HttpAgentRuntimeGateway(),
            audit=RequestAudit.recorder_of(request),
            max_message_length=settings.MAX_MESSAGE_CONTENT_LENGTH,
            run_lease_seconds=settings.SESSION_RUN_LEASE_SECONDS,
            events=DjangoEventRepository(),
        )
        message, run_id = use_case.execute(
            request.user,
            session_id,
            content,
            key,
        )
        return Response(
            {"message": ApiSerializer.message(message), "run_id": run_id},
            status=status.HTTP_202_ACCEPTED,
        )


class SessionReviewModeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=ReviewModeRequestSerializer, responses=SessionEnvelopeSerializer)
    def patch(self, request, session_id: UUID):
        mode = request.data.get("mode")
        if not isinstance(mode, str):
            return ApiErrorResponse.build(ErrorCode.INVALID_INPUT, "mode is required", 400, request)
        session = SetReviewMode(DjangoSessionRepository()).execute(request.user, session_id, mode)
        return Response({"session": ApiSerializer.session(session)})


class SessionCompactView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=ManualCompactRequestSerializer,
        responses=ManualCompactResponseSerializer,
    )
    def post(self, request, session_id: UUID):
        serializer = ManualCompactRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = CompactSessionContext(
            DjangoSessionRepository(),
            HttpAgentRuntimeGateway(),
            audit=RequestAudit.recorder_of(request),
        ).execute(
            request.user,
            session_id,
            focus=serializer.validated_data.get("focus"),
            teammate_id=serializer.validated_data.get("teammate_id"),
            request_id=request.request_id,
        )
        return Response(result.model_dump(mode="json"), status=status.HTTP_200_OK)


class InterruptResumeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=InterruptResumeRequestSerializer,
        parameters=[RETRY_AFTER_HEADER],
        responses={202: RunIdEnvelopeSerializer, 429: ErrorResponseSerializer},
    )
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
        use_case = ResumeInterrupt(
            DjangoSessionRepository(),
            HttpAgentRuntimeGateway(),
            audit=RequestAudit.recorder_of(request),
            events=DjangoEventRepository(),
            confirmations=DjangoConfirmationRepository(),
        )
        run_id = use_case.execute(
            request.user,
            session_id,
            interrupt_id,
            action,
            args,
            idempotency_key,
            request.request_id,
            expected_version=request.data.get("expected_version"),
            edits=request.data.get("edits"),
        )
        return Response({"run_id": run_id}, status=status.HTTP_202_ACCEPTED)


class SessionStopView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        parameters=[RETRY_AFTER_HEADER],
        responses={202: CancelledEnvelopeSerializer, 429: ErrorResponseSerializer},
    )
    def post(self, request, session_id: UUID):
        _session, cancelled = StopRun(
            DjangoSessionRepository(),
            HttpAgentRuntimeGateway(),
            audit=RequestAudit.recorder_of(request),
            events=DjangoEventRepository(),
            run_lease_seconds=settings.SESSION_RUN_LEASE_SECONDS,
        ).execute(request.user, session_id, request.request_id)
        return Response({"cancelled": cancelled}, status=status.HTTP_202_ACCEPTED)


class SessionEventsView(APIView):
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer, EventStreamRenderer]

    @extend_schema(responses={(200, "text/event-stream"): OpenApiTypes.STR})
    def get(self, request, session_id: UUID):
        after = request.headers.get("Last-Event-ID") or request.query_params.get("after") or "$"
        use_case = StreamSessionEvents(
            DjangoSessionRepository(),
            RedisEventStreamReader(),
            audit=RequestAudit.recorder_of(request),
        )
        events = use_case.execute(request.user, session_id, after)

        metrics = ControlPlaneMetrics.service()

        async def event_stream():
            metrics.sse_connected()
            try:
                async for item in events:
                    if item is None:
                        yield ": keepalive\n\n"
                        continue
                    entry_id, event = item
                    # `id:` is the Redis stream entry id (the resume cursor);
                    # the frame payload keeps the domain event id untouched.
                    yield f"id: {entry_id}\ndata: {event.model_dump_json()}\n\n"
            finally:
                try:
                    await events.aclose()
                finally:
                    metrics.sse_disconnected()

        response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


class SessionArtifactListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=ArtifactsEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        artifacts = ListArtifacts(
            DjangoSessionRepository(),
            DjangoArtifactRepository(),
            audit=RequestAudit.recorder_of(request),
        ).execute(request.user, session_id)
        return Response({"artifacts": [ApiSerializer.artifact(a) for a in artifacts]})


class SessionArtifactDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=ArtifactDecisionRequestSerializer, responses=ArtifactEnvelopeSerializer)
    def patch(self, request, session_id: UUID, artifact_id: UUID):
        action = request.data.get("action")
        payload = request.data.get("payload")
        if not isinstance(action, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "action is required", 400, request
            )
        artifact = DecideArtifact(
            DjangoSessionRepository(),
            DjangoArtifactRepository(),
            audit=RequestAudit.recorder_of(request),
        ).execute(request.user, session_id, artifact_id, action, payload)
        return Response({"artifact": ApiSerializer.artifact(artifact)})


class SessionArtifactExportView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=ArtifactExportRequestSerializer,
        responses=ArtifactExportEnvelopeSerializer,
    )
    def post(self, request, session_id: UUID, artifact_id: UUID):
        export_format = request.data.get("format")
        if not isinstance(export_format, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "format is required", 400, request
            )
        artifact, export = ExportArtifact(
            DjangoSessionRepository(),
            DjangoArtifactRepository(),
            MinioArtifactStore.from_settings(),
            PlanRendererRegistry(
                {ExportFormat.DOCX: DocxPlanRenderer(), ExportFormat.PDF: PdfPlanRenderer()}
            ),
            audit=RequestAudit.recorder_of(request),
        ).execute(request.user, session_id, artifact_id, export_format)
        return Response(
            {
                "artifact": ApiSerializer.artifact(artifact),
                "export": ApiSerializer.artifact_export(export),
            }
        )


class SessionArtifactExportDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    def get(self, request, session_id: UUID, artifact_id: UUID, export_format: str):
        export, data = DownloadArtifactExport(
            DjangoSessionRepository(),
            DjangoArtifactRepository(),
            MinioArtifactStore.from_settings(),
            audit=RequestAudit.recorder_of(request),
        ).execute(request.user, session_id, artifact_id, export_format)
        response = HttpResponse(data, content_type=export.content_type)
        response["Content-Disposition"] = f'attachment; filename="{export.filename}"'
        response["Content-Length"] = str(len(data))
        return response


class SessionHandoffDraftView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=HandoffDraftRequestSerializer,
        responses={201: HandoffEnvelopeSerializer},
    )
    def post(self, request, session_id: UUID):
        instruction = request.data.get("instruction", "")
        if not isinstance(instruction, str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "instruction must be a string", 400, request
            )
        use_case = CreateHandoffDraft(
            DjangoSessionRepository(),
            DjangoHandoffRepository(),
            HttpAgentRuntimeGateway(),
            audit=RequestAudit.recorder_of(request),
        )
        document = use_case.execute(request.user, session_id, instruction, request.request_id)
        return Response(
            {"handoff": ApiSerializer.handoff(document)}, status=status.HTTP_201_CREATED
        )


class SessionHandoffListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=HandoffsEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        outgoing, incoming = ListHandoffs(
            DjangoSessionRepository(),
            DjangoHandoffRepository(),
            audit=RequestAudit.recorder_of(request),
        ).execute(request.user, session_id)
        return Response(
            {
                "handoffs": [ApiSerializer.handoff(doc) for doc in outgoing],
                "incoming": ApiSerializer.handoff(incoming) if incoming else None,
            }
        )


class HandoffConfirmView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=HandoffConfirmRequestSerializer,
        responses=HandoffConfirmEnvelopeSerializer,
    )
    def post(self, request, session_id: UUID, handoff_id: UUID):
        idempotency_key = request.headers.get("Idempotency-Key")
        if not idempotency_key:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "Idempotency-Key header is required", 400, request
            )
        edits: dict = {}
        for field in ("prompt", "payload", "artifact_refs", "suggested_skills"):
            if field in request.data:
                edits[field] = request.data.get(field)
        if "prompt" in edits and not isinstance(edits["prompt"], str):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "prompt must be a string", 400, request
            )
        if "payload" in edits and not isinstance(edits["payload"], dict):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "payload must be an object", 400, request
            )
        for field in ("artifact_refs", "suggested_skills"):
            if field in edits and not (
                isinstance(edits[field], list)
                and all(isinstance(item, str) for item in edits[field])
            ):
                return ApiErrorResponse.build(
                    ErrorCode.INVALID_INPUT, f"{field} must be a list of strings", 400, request
                )
        use_case = ConfirmHandoff(
            DjangoSessionRepository(),
            DjangoHandoffRepository(),
            DjangoOutboxRepository(),
            audit=RequestAudit.recorder_of(request),
        )
        document, downstream = use_case.execute(
            request.user,
            session_id,
            handoff_id,
            idempotency_key,
            edits,
            request.request_id,
        )
        return Response(
            {
                "handoff": ApiSerializer.handoff(document),
                "session": ApiSerializer.session(downstream),
            }
        )


class SessionHandoffRetryView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={202: SessionEnvelopeSerializer})
    def post(self, request, session_id: UUID):
        session = RetryHandoffInitialization(
            DjangoSessionRepository(),
            DjangoHandoffRepository(),
            DjangoOutboxRepository(),
            audit=RequestAudit.recorder_of(request),
        ).execute(request.user, session_id, request.request_id)
        return Response(
            {"session": ApiSerializer.session(session)}, status=status.HTTP_202_ACCEPTED
        )


class SessionHandoffContextView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=HandoffContextEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        handoff, artifacts = GetHandoffContext(
            DjangoSessionRepository(),
            DjangoHandoffRepository(),
            DjangoArtifactRepository(),
            audit=RequestAudit.recorder_of(request),
        ).execute(request.user, session_id)
        return Response(
            {
                "handoff": ApiSerializer.handoff(handoff) if handoff else None,
                "artifacts": [ApiSerializer.artifact(a) for a in artifacts],
            }
        )


class SessionReferencedArtifactView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=ArtifactEnvelopeSerializer)
    def get(self, request, session_id: UUID, artifact_id: UUID):
        artifact = GetHandoffContext(
            DjangoSessionRepository(),
            DjangoHandoffRepository(),
            DjangoArtifactRepository(),
            audit=RequestAudit.recorder_of(request),
        ).referenced_artifact(request.user, session_id, artifact_id)
        return Response({"artifact": ApiSerializer.artifact(artifact)})


class AdminAuditLogListView(APIView):
    permission_classes = [IsAuthenticated]
    required_roles = ("admin",)

    @extend_schema(responses=AuditEntriesEnvelopeSerializer)
    def get(self, request):
        params = request.query_params
        resource_id_raw = params.get("resource_id")
        resource_id = None
        if resource_id_raw:
            try:
                resource_id = UUID(resource_id_raw)
            except ValueError:
                return ApiErrorResponse.build(
                    ErrorCode.INVALID_INPUT, "invalid resource_id", 400, request
                )
        outcome = params.get("outcome")
        if outcome is not None and outcome not in AUDIT_OUTCOMES:
            return ApiErrorResponse.build(ErrorCode.INVALID_INPUT, "invalid outcome", 400, request)
        try:
            limit = int(params.get("limit", "50"))
            offset = int(params.get("offset", "0"))
        except ValueError:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "invalid limit or offset", 400, request
            )
        query = AuditQuery(
            action=params.get("action"),
            resource_type=params.get("resource_type"),
            resource_id=resource_id,
            outcome=outcome,
            limit=limit,
            offset=offset,
        )
        entries = ListAuditLogs(DjangoAuditRepository()).execute(request.user, query)
        request_audit = RequestAudit.of(request)
        if request_audit is not None:
            request_audit.record(
                tenant_id=request.user.tenant_id,
                actor_id=request.user.id,
                action=AuditAction.ADMIN_AUDIT_VIEWED,
                resource_type="audit_log",
                detail={"filters": {k: v for k, v in params.items() if v}},
            )
        return Response({"entries": [ApiSerializer.audit_entry(e) for e in entries]})


@extend_schema(exclude=True)
class OpenAPIView(APIView):
    anonymous_allowed = True
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        schema = SchemaGenerator().get_schema(request=request, public=True)
        return Response(schema)

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from uuid import UUID

import redis
from application.audit.model import AuditAction, AuditOutcome
from application.audit.use_case import AuditRecorder
from application.ratelimit.model import RateLimitRule
from django.conf import settings
from django.http import JsonResponse
from django.urls import Resolver404, resolve
from sextans_common import LogContext, Uuid7
from sextans_contracts import ErrorCode

from adapter.db.repositories import DjangoAuditRepository, DjangoUserRepository
from adapter.ratelimit.redis_window import RedisSlidingWindowLimiter
from adapter.web.audit import RequestAudit, RequestMetadata

logger = logging.getLogger(__name__)

SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")


class RequestPathSession:
    """Extracts the session id from /api/sessions/<uuid>... paths for log context."""

    PATTERN = re.compile(r"^/api/sessions/([0-9a-fA-F-]{36})(?:/|$)")

    @staticmethod
    def extract(path: str) -> str | None:
        match = RequestPathSession.PATTERN.match(path)
        return match.group(1) if match else None


class RequestIDMiddleware:
    """Layer 1: assign or propagate X-Request-ID and bind request log context."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        request.request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
        tokens = LogContext.bind(
            request_id=request.request_id,
            session_id=RequestPathSession.extract(request.path),
        )
        try:
            response = self.get_response(request)
        finally:
            LogContext.reset(tokens)
        response["X-Request-ID"] = request.request_id
        return response


class TenantMiddleware:
    """Layer 2: resolve the requested tenant (X-Tenant-ID) before authentication."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        request.tenant_id = None
        header = request.headers.get("X-Tenant-ID")
        if header:
            try:
                request.tenant_id = UUID(header)
            except ValueError:
                return JsonResponse(
                    {
                        "code": ErrorCode.INVALID_INPUT.value,
                        "message": "invalid X-Tenant-ID",
                        "request_id": getattr(request, "request_id", None),
                    },
                    status=400,
                )
        if request.tenant_id is None:
            return self.get_response(request)
        tokens = LogContext.bind(tenant_id=str(request.tenant_id))
        try:
            return self.get_response(request)
        finally:
            LogContext.reset(tokens)


class SessionAuthMiddleware:
    """Layer 3: resolve the domain User from the Django session."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response
        self._audit = AuditRecorder(DjangoAuditRepository())

    def __call__(self, request):
        request.user = None
        requested_tenant = getattr(request, "tenant_id", None)
        user_id = request.session.get("user_id") if hasattr(request, "session") else None
        if user_id:
            try:
                repo = DjangoUserRepository()
                user = repo.find_by_id(UUID(user_id))
                if user is not None and user.is_active:
                    tenant = repo.find_tenant(user.tenant_id)
                    if tenant is not None and tenant.is_active:
                        if requested_tenant is not None and requested_tenant != user.tenant_id:
                            metadata = RequestMetadata.from_request(request)
                            self._audit.with_context(metadata.to_context()).record(
                                tenant_id=user.tenant_id,
                                actor_id=user.id,
                                action=AuditAction.PERMISSION_DENIED,
                                outcome=AuditOutcome.DENIED,
                                resource_type="endpoint",
                                detail={
                                    "reason": "tenant_mismatch",
                                    "method": request.method,
                                    "path": request.path,
                                },
                            )
                            return JsonResponse(
                                {
                                    "code": ErrorCode.FORBIDDEN.value,
                                    "message": "tenant mismatch",
                                    "request_id": metadata.request_id,
                                },
                                status=403,
                            )
                        request.user = user
                        request.tenant_id = user.tenant_id
            except Exception:
                logger.exception("failed to resolve session user")
        tokens = (
            LogContext.bind(tenant_id=str(request.tenant_id))
            if request.tenant_id is not None
            else []
        )
        try:
            return self.get_response(request)
        finally:
            LogContext.reset(tokens)


class AuthorizationMiddleware:
    """Layer 4: RBAC checks driven by declarative attributes on views.

    Runs in ``__call__`` (before RateLimitMiddleware and Django built-ins) so a
    forbidden request is rejected without consuming rate-limit budget or reaching
    CSRF/view processing.
    """

    def __init__(self, get_response) -> None:
        self.get_response = get_response
        self._audit = AuditRecorder(DjangoAuditRepository())

    def __call__(self, request):
        denied = self._authorize(request)
        if denied is not None:
            return denied
        return self.get_response(request)

    def _authorize(self, request):
        view_class = self._view_class(request)
        if view_class is None or getattr(view_class, "anonymous_allowed", False):
            return None
        user = getattr(request, "user", None)
        if user is None:
            return JsonResponse(
                {
                    "code": ErrorCode.UNAUTHENTICATED.value,
                    "message": "authentication required",
                    "request_id": getattr(request, "request_id", None),
                },
                status=401,
            )
        required_roles = getattr(view_class, "required_roles", None)
        if required_roles is not None and user.role not in required_roles:
            return self._deny(request, user, "role_not_allowed")
        if request.method not in SAFE_METHODS:
            write_roles = getattr(view_class, "write_roles", ("admin", "member"))
            if user.role not in write_roles:
                return self._deny(request, user, "read_only_role")
        return None

    @staticmethod
    def _view_class(request):
        try:
            match = resolve(request.path_info)
        except Resolver404:
            return None
        view_func = match.func
        return getattr(view_func, "cls", None) or getattr(view_func, "view_class", None)

    def _deny(self, request, user, reason: str) -> JsonResponse:
        metadata = RequestMetadata.from_request(request)
        self._audit.with_context(metadata.to_context()).record(
            tenant_id=user.tenant_id,
            actor_id=user.id,
            action=AuditAction.PERMISSION_DENIED,
            outcome=AuditOutcome.DENIED,
            resource_type="endpoint",
            detail={
                "reason": reason,
                "role": user.role,
                "method": request.method,
                "path": request.path,
            },
        )
        return JsonResponse(
            {
                "code": ErrorCode.FORBIDDEN.value,
                "message": "forbidden",
                "request_id": metadata.request_id,
            },
            status=403,
        )


class AuditMiddleware:
    """Layer 5: bind request metadata and flush buffered audit entries."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        metadata = RequestMetadata.from_request(request)
        recorder = AuditRecorder(DjangoAuditRepository()).with_context(metadata.to_context())
        request.audit = RequestAudit(recorder)
        try:
            response = self.get_response(request)
        finally:
            try:
                request.audit.flush()
            except Exception:
                logger.exception(
                    "failed to flush audit entries request_id=%s", metadata.request_id
                )
        return response


class RateLimitMiddleware:
    """Layer 6: Redis sliding-window limits (login per IP and username, reads/writes per user)."""

    LOGIN_PATHS = ("/api/auth/login", "/api/auth/oidc/callback")
    LOGIN_USERNAME_PATHS = ("/api/auth/login",)

    def __init__(self, get_response) -> None:
        self.get_response = get_response
        self._limiter: RedisSlidingWindowLimiter | None = None

    def _get_limiter(self) -> RedisSlidingWindowLimiter:
        if self._limiter is None:
            client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
            self._limiter = RedisSlidingWindowLimiter(
                client, prefix=settings.RATE_LIMIT_KEY_PREFIX
            )
        return self._limiter

    @staticmethod
    def _login_username(request) -> str | None:
        if request.path not in RateLimitMiddleware.LOGIN_USERNAME_PATHS:
            return None
        if request.method != "POST":
            return None
        try:
            payload = json.loads(request.body or b"{}")
        except (TypeError, ValueError, UnicodeDecodeError):
            return None
        username = payload.get("username") if isinstance(payload, dict) else None
        if not isinstance(username, str):
            return None
        normalized = username.strip().lower()
        return normalized or None

    def _rules(self, request) -> list[tuple[RateLimitRule, str]]:
        if request.path in self.LOGIN_PATHS:
            ip = RequestMetadata.from_request(request).ip or "unknown"
            limit, window = settings.RATE_LIMIT_LOGIN
            rules = [(RateLimitRule("login", limit, window), ip)]
            username = self._login_username(request)
            if username is not None:
                limit, window = settings.RATE_LIMIT_LOGIN_USERNAME
                digest = hashlib.sha256(username.encode("utf-8")).hexdigest()
                rules.append((RateLimitRule("login_username", limit, window), digest))
            return rules
        user = getattr(request, "user", None)
        if user is None:
            return []
        if request.method in SAFE_METHODS:
            limit, window = settings.RATE_LIMIT_READ
            return [(RateLimitRule("read", limit, window), str(user.id))]
        limit, window = settings.RATE_LIMIT_WRITE
        return [(RateLimitRule("write", limit, window), str(user.id))]

    def __call__(self, request):
        for rule, key in self._rules(request):
            try:
                decision = self._get_limiter().hit(rule, key)
            except Exception:
                logger.exception("rate limiter unavailable; allowing request")
                continue
            if not decision.allowed:
                response = JsonResponse(
                    {
                        "code": ErrorCode.RATE_LIMITED.value,
                        "message": "too many requests",
                        "request_id": getattr(request, "request_id", None),
                    },
                    status=429,
                )
                response["Retry-After"] = str(decision.retry_after)
                return response
        return self.get_response(request)


class ResponseBufferingMiddleware:
    """Layer 7 (built-ins): render regular responses; pass SSE streams through untouched."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        content_type = response.get("Content-Type", "")
        if getattr(response, "streaming", False) or content_type.startswith("text/event-stream"):
            return response
        if hasattr(response, "content"):
            _ = response.content
        return response


class ExceptionLoggingMiddleware:
    """Layer 8: log unhandled errors and return a stack-free JSON response."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        started = time.monotonic()
        try:
            response = self.get_response(request)
        except Exception:
            logger.exception(
                "unhandled error request_id=%s path=%s",
                getattr(request, "request_id", None),
                request.path,
            )
            response = JsonResponse(
                {
                    "code": ErrorCode.INTERNAL.value,
                    "message": "internal server error",
                    "request_id": getattr(request, "request_id", None),
                },
                status=500,
            )
        logger.info(
            "request request_id=%s method=%s path=%s status=%s duration_ms=%d",
            getattr(request, "request_id", None),
            request.method,
            request.path,
            response.status_code,
            int((time.monotonic() - started) * 1000),
        )
        return response

from __future__ import annotations

import logging
import time
from uuid import UUID

from django.http import JsonResponse
from sextans_common import Uuid7

from adapter.db.repositories import DjangoUserRepository

logger = logging.getLogger(__name__)


class RequestIDMiddleware:
    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        request.request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
        response = self.get_response(request)
        response["X-Request-ID"] = request.request_id
        return response


class SessionAuthMiddleware:
    """Resolve the logged-in domain User from the Django session."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        request.user = None
        request.tenant_id = None
        user_id = request.session.get("user_id") if hasattr(request, "session") else None
        if user_id:
            try:
                repo = DjangoUserRepository()
                user = repo.find_by_id(UUID(user_id))
                if user is not None and user.is_active:
                    tenant = repo.find_tenant(user.tenant_id)
                    if tenant is not None and tenant.is_active:
                        request.user = user
                        request.tenant_id = user.tenant_id
            except Exception:
                logger.exception("failed to resolve session user")
        return self.get_response(request)


class TenantMiddleware:
    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        request.tenant_id = user.tenant_id if user is not None else None
        return self.get_response(request)


class ExceptionLoggingMiddleware:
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
                    "code": "INTERNAL",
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

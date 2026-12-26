from __future__ import annotations

from django.middleware.csrf import CsrfViewMiddleware
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")


class CsrfProtectionPolicy:
    """Applies Django's CSRF check to DRF views (which are csrf_exempt by default)."""

    def enforce(self, request: Request | object) -> None:
        django_request = getattr(request, "_request", request)
        if django_request.method in SAFE_METHODS:
            return
        if getattr(django_request, "_dont_enforce_csrf_checks", False):
            return
        check = CsrfViewMiddleware(lambda req: None)
        check.process_request(django_request)
        reason = check.process_view(django_request, None, (), {})
        if reason:
            raise PermissionDenied(f"CSRF Failed: {reason}")


CsrfEnforcer = CsrfProtectionPolicy()


class DomainSessionAuthentication(BaseAuthentication):
    """Uses the domain User loaded by SessionAuthMiddleware; enforces CSRF on writes."""

    def authenticate(self, request: Request):
        CsrfEnforcer.enforce(request)
        user = getattr(request._request, "user", None)
        if user is None:
            return None
        return (user, None)

    def authenticate_header(self, request: Request) -> str:
        return "Session"

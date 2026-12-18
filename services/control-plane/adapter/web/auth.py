from __future__ import annotations

from django.middleware.csrf import CsrfViewMiddleware
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")


class DomainSessionAuthentication(BaseAuthentication):
    """Uses the domain User loaded by SessionAuthMiddleware; enforces CSRF on writes."""

    def authenticate(self, request: Request):
        django_request = request._request
        if request.method not in SAFE_METHODS and not getattr(
            django_request, "_dont_enforce_csrf_checks", False
        ):
            check = CsrfViewMiddleware(lambda req: None)
            check.process_request(django_request)
            reason = check.process_view(django_request, None, (), {})
            if reason:
                raise PermissionDenied(f"CSRF Failed: {reason}")
        user = getattr(django_request, "user", None)
        if user is None:
            return None
        return (user, None)

    def authenticate_header(self, request: Request) -> str:
        return "Session"

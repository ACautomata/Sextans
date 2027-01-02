from __future__ import annotations

from uuid import UUID

import jwt
from sextans.common import InternalToken
from sextans.contracts import ErrorCode


class InternalApiFailure(Exception):
    """Rejection raised by the internal HTTP surface, carrying its HTTP status and code."""

    def __init__(self, status_code: int, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class InternalScopeVerifier:
    """Verifies a service-to-service internal JWT and extracts the tenant it carries."""

    def __init__(self, secret: str, required_scope: str) -> None:
        self._secret = secret
        self._required_scope = required_scope

    def verify(self, authorization: str | None) -> dict:
        if not authorization or not authorization.startswith("Bearer "):
            raise InternalApiFailure(
                401, ErrorCode.UNAUTHENTICATED, "missing internal token"
            )
        token = authorization.removeprefix("Bearer ").strip()
        try:
            claims = InternalToken.verify(
                token, secret=self._secret, required_scope=self._required_scope
            )
        except jwt.InvalidTokenError as exc:
            raise InternalApiFailure(
                401, ErrorCode.UNAUTHENTICATED, "invalid internal token"
            ) from exc
        return claims

    def tenant_of(self, authorization: str | None) -> UUID:
        claims = self.verify(authorization)
        tenant = claims.get("tenant_id")
        if not tenant:
            raise InternalApiFailure(
                401, ErrorCode.UNAUTHENTICATED, "internal token is missing tenant_id"
            )
        try:
            return UUID(str(tenant))
        except ValueError as exc:
            raise InternalApiFailure(
                401, ErrorCode.UNAUTHENTICATED, "internal token tenant_id is invalid"
            ) from exc

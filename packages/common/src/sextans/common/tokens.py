from __future__ import annotations

import time
from typing import Any

import jwt

INTERNAL_JWT_ALGORITHM = "HS256"


class InternalTokenIssuer:
    """Issues and verifies short-lived service-to-service JWTs."""

    def issue(
        self,
        *,
        secret: str,
        tenant_id: str,
        user_id: str,
        request_id: str,
        scope: str,
        ttl_seconds: int = 60,
        role: str | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        allowed_tools: list[str] | tuple[str, ...] | None = None,
        teammate_id: str | None = None,
        session_id: str | None = None,
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "request_id": request_id,
            "scope": scope,
            "iat": now,
            "exp": now + ttl_seconds,
        }
        if role:
            payload["role"] = role
        payload["actor_kind"] = actor_kind
        payload["actor_id"] = actor_id
        if allowed_tools is not None:
            payload["allowed_tools"] = list(allowed_tools)
        if teammate_id is not None:
            payload["teammate_id"] = teammate_id
        if session_id is not None:
            payload["session_id"] = session_id
        return jwt.encode(payload, secret, algorithm=INTERNAL_JWT_ALGORITHM)

    def verify(
        self, token: str, *, secret: str, required_scope: str | None = None
    ) -> dict[str, Any]:
        payload = jwt.decode(token, secret, algorithms=[INTERNAL_JWT_ALGORITHM])
        if required_scope is not None and payload.get("scope") != required_scope:
            raise jwt.InvalidTokenError("scope mismatch")
        return payload


InternalToken = InternalTokenIssuer()

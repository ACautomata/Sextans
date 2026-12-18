from __future__ import annotations

import os
import time
import uuid
from typing import Any

import jwt

INTERNAL_JWT_ALGORITHM = "HS256"


class Uuid7:
    """Time-ordered UUIDv7 (RFC 9562)."""

    @staticmethod
    def new() -> uuid.UUID:
        timestamp_ms = int(time.time() * 1000)
        rand = int.from_bytes(os.urandom(10), "big")
        value = (timestamp_ms & ((1 << 48) - 1)) << 80
        value |= 0x7 << 76
        value |= ((rand >> 62) & 0xFFF) << 64
        value |= 0x2 << 62
        value |= rand & ((1 << 62) - 1)
        return uuid.UUID(int=value)


class InternalToken:
    """Short-lived service-to-service JWT."""

    @staticmethod
    def issue(
        *,
        secret: str,
        tenant_id: str,
        user_id: str,
        request_id: str,
        scope: str,
        ttl_seconds: int = 60,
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
        return jwt.encode(payload, secret, algorithm=INTERNAL_JWT_ALGORITHM)

    @staticmethod
    def verify(
        token: str, *, secret: str, required_scope: str | None = None
    ) -> dict[str, Any]:
        payload = jwt.decode(token, secret, algorithms=[INTERNAL_JWT_ALGORITHM])
        if required_scope is not None and payload.get("scope") != required_scope:
            raise jwt.InvalidTokenError("scope mismatch")
        return payload


class SessionEventStream:
    """Redis Stream key convention for per-session runtime events."""

    @staticmethod
    def key(session_id: object) -> str:
        return f"session:{session_id}:events"


class RedactingFilter:
    """Logging filter that masks credential-like values."""

    SENSITIVE_KEYS = ("password", "token", "api_key", "authorization", "cookie", "secret")

    def filter(self, record: Any) -> bool:
        msg = str(record.getMessage())
        lowered = msg.lower()
        for key in self.SENSITIVE_KEYS:
            if f"{key}=" in lowered or f"{key}:" in lowered:
                record.msg = "[redacted]"
                record.args = ()
                break
        return True


__all__ = [
    "INTERNAL_JWT_ALGORITHM",
    "InternalToken",
    "RedactingFilter",
    "SessionEventStream",
    "Uuid7",
]

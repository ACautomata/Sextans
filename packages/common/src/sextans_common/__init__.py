from __future__ import annotations

import os
import re
import time
import uuid
from typing import Any

import jwt

INTERNAL_JWT_ALGORITHM = "HS256"
DEMO_TENANT_ID = "0190f000-0000-7000-8000-000000000001"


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
        role: str | None = None,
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


class HandoffEventStream:
    """Redis Stream key convention for confirmed handoff events (outbox relay -> runtime)."""

    KEY = "handoff:events"

    @staticmethod
    def key() -> str:
        return HandoffEventStream.KEY


class RedactingFilter:
    """Logging filter that masks credentials and personal data in log records."""

    BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
    KEY_VALUE_PATTERN = re.compile(
        r"(?i)\b(password|passwd|secret|token|api_key|apikey|authorization|cookie|"
        r"csrf_token|sessionid|code_verifier|client_secret)\b(\s*[=:]\s*)"
        r"(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
    )
    EMAIL_PATTERN = re.compile(
        r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})"
    )
    PHONE_PATTERN = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")

    @staticmethod
    def redact(text: str) -> str:
        masked = RedactingFilter.BEARER_PATTERN.sub("Bearer [REDACTED]", text)
        masked = RedactingFilter.KEY_VALUE_PATTERN.sub(r"\1\2[REDACTED]", masked)
        masked = RedactingFilter.PHONE_PATTERN.sub(r"\1****\2", masked)
        masked = RedactingFilter.EMAIL_PATTERN.sub(r"\1***@\2", masked)
        return masked

    def filter(self, record: Any) -> bool:
        message = str(record.getMessage())
        redacted = self.redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


__all__ = [
    "DEMO_TENANT_ID",
    "HandoffEventStream",
    "INTERNAL_JWT_ALGORITHM",
    "InternalToken",
    "RedactingFilter",
    "SessionEventStream",
    "Uuid7",
]

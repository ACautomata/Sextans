from __future__ import annotations

import os
import time
import uuid
from typing import Any

import jwt

from sextans_common.health import (
    HealthEndpoint,
    HealthHttpServer,
    HealthProbe,
    HealthRequestHandler,
)
from sextans_common.metrics import (
    Counter,
    Gauge,
    Histogram,
    LabelSet,
    MetricsRegistry,
    ServiceMetrics,
)
from sextans_common.redaction import RedactingFilter
from sextans_common.structured_logging import (
    JsonLogFormatter,
    LogContext,
    LogContextScope,
    LoggingSetup,
)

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

__all__ = [
    "DEMO_TENANT_ID",
    "Counter",
    "Gauge",
    "HandoffEventStream",
    "HealthEndpoint",
    "HealthHttpServer",
    "HealthProbe",
    "HealthRequestHandler",
    "Histogram",
    "INTERNAL_JWT_ALGORITHM",
    "InternalToken",
    "JsonLogFormatter",
    "LabelSet",
    "LogContext",
    "LogContextScope",
    "LoggingSetup",
    "MetricsRegistry",
    "RedactingFilter",
    "ServiceMetrics",
    "SessionEventStream",
    "Uuid7",
]

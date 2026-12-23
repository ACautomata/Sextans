from __future__ import annotations

from sextans_common.archive import RawArchiveSerializer, SerializedArchivePayload
from sextans_common.database import DatabaseUrl
from sextans_common.health import (
    HealthEndpoint,
    HealthHttpServer,
    HealthProbe,
    HealthRequestHandler,
)
from sextans_common.http import RequestIdMiddleware
from sextans_common.ids import Uuid7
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
from sextans_common.tokens import INTERNAL_JWT_ALGORITHM, InternalToken

DEMO_TENANT_ID = "0190f000-0000-7000-8000-000000000001"




class SessionEventStream:
    """Redis Stream key conventions for per-session runtime events.

    Every event is written to the bounded replay stream (``key``) used by SSE clients.
    Events the control-plane must persist are also written to a separate durable stream
    (``durable_key``) without a MAXLEN cap, so trimming the replay stream cannot drop
    them before the consumer processes them.

    Active streams are registered in sorted sets scored by their expiry timestamp
    (``REGISTRY_KEY`` for replay streams, ``DURABLE_REGISTRY_KEY`` for durable streams),
    so consumers discover streams without scanning the keyspace and expired streams
    prune themselves.
    """

    REGISTRY_KEY = "session:events:streams"
    DURABLE_REGISTRY_KEY = "session:events:durable:streams"

    @staticmethod
    def key(session_id: object) -> str:
        return f"session:{session_id}:events"

    @staticmethod
    def registry_key() -> str:
        return SessionEventStream.REGISTRY_KEY

    @staticmethod
    def durable_key(session_id: object) -> str:
        return f"session:{session_id}:events:durable"

    @staticmethod
    def durable_registry_key() -> str:
        return SessionEventStream.DURABLE_REGISTRY_KEY


class HandoffEventStream:
    """Redis Stream key convention for confirmed handoff events (outbox relay -> runtime)."""

    KEY = "handoff:events"

    @staticmethod
    def key() -> str:
        return HandoffEventStream.KEY


__all__ = [
    "RawArchiveSerializer",
    "SerializedArchivePayload",
    "DEMO_TENANT_ID",
    "DatabaseUrl",
    "RequestIdMiddleware",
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

from __future__ import annotations

from sextans.common.archive import RawArchiveSerializer, SerializedArchivePayload
from sextans.common.database import DatabaseUrl
from sextans.common.health import (
    HealthEndpoint,
    HealthHttpServer,
    HealthProbe,
    HealthRequestHandler,
)
from sextans.common.http import RequestIdMiddleware
from sextans.common.ids import Uuid7
from sextans.common.metrics import (
    Counter,
    Gauge,
    Histogram,
    LabelSet,
    MetricsRegistry,
    ServiceMetrics,
)
from sextans.common.redaction import RedactingFilter
from sextans.common.structured_logging import (
    JsonLogFormatter,
    LogContext,
    LogContextScope,
    LoggingSetup,
)
from sextans.common.tokens import INTERNAL_JWT_ALGORITHM, InternalToken

DEMO_TENANT_ID = "0190f000-0000-7000-8000-000000000001"




class SessionEventStreamKeys:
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

    def key(self, session_id: object) -> str:
        return f"session:{session_id}:events"

    def registry_key(self) -> str:
        return self.REGISTRY_KEY

    def durable_key(self, session_id: object) -> str:
        return f"session:{session_id}:events:durable"

    def durable_registry_key(self) -> str:
        return self.DURABLE_REGISTRY_KEY


SessionEventStream = SessionEventStreamKeys()


class HandoffEventStreamKeys:
    """Redis Stream key convention for confirmed handoff events (outbox relay -> runtime)."""

    KEY = "handoff:events"

    def key(self) -> str:
        return self.KEY


HandoffEventStream = HandoffEventStreamKeys()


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

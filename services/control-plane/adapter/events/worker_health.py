from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from django.db import connections
from sextans.common import HealthEndpoint, HealthProbe, ServiceMetrics


class WorkerHealthEndpoint:
    """Exposes /healthz, /readyz, and /metrics for a Django management-command worker."""

    def __init__(
        self,
        service: str,
        port: int,
        readiness: Callable[[], Mapping[str, str]],
        metrics: ServiceMetrics | None = None,
    ) -> None:
        self._probe = HealthProbe(
            service=service,
            metrics=metrics or ServiceMetrics(service=service),
            readiness=readiness,
        )
        self._endpoint = HealthEndpoint(self._probe, host="0.0.0.0", port=port)

    @property
    def base_url(self) -> str:
        return self._endpoint.base_url

    @property
    def port(self) -> int:
        return self._endpoint.port

    def start(self) -> WorkerHealthEndpoint:
        self._endpoint.start()
        return self

    def stop(self) -> None:
        self._endpoint.stop()


class OutboxRelayReadiness:
    """Readiness checks for the outbox relay worker: PostgreSQL and Redis."""

    def __init__(self, outbox: Any, redis_client: Any) -> None:
        self._outbox = outbox
        self._redis = redis_client

    def checks(self) -> dict[str, str]:
        return {
            "postgres": self._postgres_status(),
            "redis": self._redis_status(),
        }

    def _postgres_status(self) -> str:
        try:
            self._outbox.pending_count()
        except Exception:
            return "error"
        return "ok"

    def _redis_status(self) -> str:
        try:
            self._redis.ping()
        except Exception:
            return "error"
        return "ok"


class EventConsumerReadiness:
    """Readiness checks for the event consumer worker: PostgreSQL and Redis."""

    def __init__(self, redis_client: Any) -> None:
        self._redis = redis_client

    def checks(self) -> dict[str, str]:
        return {
            "postgres": self._postgres_status(),
            "redis": self._redis_status(),
        }

    @staticmethod
    def _postgres_status() -> str:
        try:
            with connections["session"].cursor() as cursor:
                cursor.execute("SELECT 1")
        except Exception:
            return "error"
        return "ok"

    def _redis_status(self) -> str:
        try:
            self._redis.ping()
        except Exception:
            return "error"
        return "ok"

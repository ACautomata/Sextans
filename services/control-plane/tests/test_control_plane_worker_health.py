from __future__ import annotations

import urllib.error
import urllib.request

import pytest
from adapter.events.worker_health import EventConsumerReadiness, WorkerHealthEndpoint
from sextans.common import ServiceMetrics


class FakeRedis:
    def __init__(self, healthy: bool = True) -> None:
        self.healthy = healthy

    def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("redis down")
        return True


class TestControlPlaneWorkerHealth:
    def get(self, url: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    @pytest.mark.django_db(databases=["default", "session"])
    def test_event_consumer_readiness_checks_postgres_and_redis(self) -> None:
        readiness = EventConsumerReadiness(FakeRedis())
        assert readiness.checks() == {"postgres": "ok", "redis": "ok"}
        failing = EventConsumerReadiness(FakeRedis(healthy=False))
        assert failing.checks() == {"postgres": "ok", "redis": "error"}

    def test_worker_health_endpoint_serves_health_ready_and_metrics(self) -> None:
        metrics = ServiceMetrics(service="control-plane-consumer")
        endpoint = WorkerHealthEndpoint(
            service="control-plane-consumer",
            port=0,
            readiness=lambda: {"postgres": "ok", "redis": "ok"},
            metrics=metrics,
        ).start()
        try:
            assert self.get(f"{endpoint.base_url}/healthz")[0] == 200
            code, body = self.get(f"{endpoint.base_url}/readyz")
            assert code == 200
            assert "postgres" in body
            code, body = self.get(f"{endpoint.base_url}/metrics")
            assert code == 200
            assert 'sextans_build_info{service="control-plane-consumer"' in body
        finally:
            endpoint.stop()

    def test_worker_health_endpoint_reports_degraded_readiness(self) -> None:
        endpoint = WorkerHealthEndpoint(
            service="control-plane-consumer",
            port=0,
            readiness=lambda: {"postgres": "ok", "redis": "error"},
        ).start()
        try:
            code, body = self.get(f"{endpoint.base_url}/readyz")
            assert code == 503
            assert "degraded" in body
        finally:
            endpoint.stop()

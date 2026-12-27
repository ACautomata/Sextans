from __future__ import annotations

import urllib.error
import urllib.request

from sextans.common import HealthEndpoint, HealthProbe, MetricsRegistry, ServiceMetrics


class TestHealth:
    def get(self, url: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_health_endpoint_serves_liveness_readiness_and_metrics(self) -> None:
        metrics = ServiceMetrics(service="knowledge-ingest")
        metrics.set_queue_depth(queue="knowledge_ingest", value=3)
        probe = HealthProbe(
            service="knowledge-ingest",
            metrics=metrics,
            readiness=lambda: {"postgres": "ok", "minio": "ok"},
        )
        endpoint = HealthEndpoint(probe, host="127.0.0.1", port=0).start()
        try:
            status, body = self.get(f"{endpoint.base_url}/healthz")
            assert status == 200
            assert '"status": "ok"' in body or '"status":"ok"' in body
            status, body = self.get(f"{endpoint.base_url}/readyz")
            assert status == 200
            assert "postgres" in body
            status, body = self.get(f"{endpoint.base_url}/metrics")
            assert status == 200
            assert (
                'sextans_queue_depth{queue="knowledge_ingest",service="knowledge-ingest"} 3.0'
                in body
            )
            status, _ = self.get(f"{endpoint.base_url}/unknown")
            assert status == 404
        finally:
            endpoint.stop()

    def test_health_endpoint_reports_degraded_readiness_with_503(self) -> None:
        metrics = ServiceMetrics(service="outbox-relay")
        probe = HealthProbe(
            service="outbox-relay",
            metrics=metrics,
            readiness=lambda: {"postgres": "ok", "redis": "error"},
        )
        endpoint = HealthEndpoint(probe, host="127.0.0.1", port=0).start()
        try:
            status, body = self.get(f"{endpoint.base_url}/readyz")
            assert status == 503
            assert "degraded" in body
            assert "redis" in body
        finally:
            endpoint.stop()

    def test_health_probe_reports_liveness_failure(self) -> None:
        probe = HealthProbe(
            service="worker",
            metrics=ServiceMetrics(service="worker"),
            readiness=lambda: {"postgres": "ok"},
            liveness=lambda: False,
        )
        status, payload = probe.liveness_response()
        assert status == 503
        assert payload["status"] == "error"

    def test_health_probe_reports_readiness_exception_as_error(self) -> None:
        def failing() -> dict[str, str]:
            raise RuntimeError("db down")

        probe = HealthProbe(
            service="worker",
            metrics=MetricsRegistry(),
            readiness=failing,
        )
        status, payload = probe.readiness_response()
        assert status == 503
        assert payload["status"] == "degraded"
        assert payload["checks"]["readiness"] == "error"

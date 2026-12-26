from __future__ import annotations

import httpx


class TestTemplateObservability:
    """Experiment template database role and tool behavior."""

    async def test_health_ready_and_metrics_endpoints(self, mcp_server) -> None:
        async with httpx.AsyncClient(base_url=mcp_server.base_url) as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")
            metrics = await client.get("/metrics")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert ready.status_code == 200
        assert metrics.status_code == 200
        assert metrics.headers["content-type"].startswith("text/plain")
        body = metrics.text
        assert 'sextans_build_info{service="experiment-templates"' in body
        assert (
            'sextans_http_requests_total{method="GET",route="/healthz",'
            'service="experiment-templates",status="200"} 1.0'
        ) in body
        assert "sextans_http_request_duration_seconds_count" in body

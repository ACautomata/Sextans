from __future__ import annotations

import json

import httpx
from knowledge.config import RetrievalSettings, ServerSettings, Settings
from knowledge.main import KnowledgeApplication
from knowledge_support import TEST_DATABASE_URL, TEST_JWT_SECRET, ScriptedRewriter


class TestKnowledgeObservability:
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
        assert 'sextans_build_info{service="knowledge"' in body
        assert (
            'sextans_http_requests_total{method="GET",route="/healthz",'
            'service="knowledge",status="200"} 1.0'
        ) in body
        assert "sextans_http_request_duration_seconds_count" in body

    async def test_readyz_reports_minio_when_probe_configured(self, repository, embedder) -> None:
        settings = Settings(
            database_url=TEST_DATABASE_URL,
            internal_jwt_secret=TEST_JWT_SECRET,
            llm=Settings.from_env().llm,
            server=ServerSettings(required_scope="mcp:knowledge"),
            retrieval=RetrievalSettings(fallback_enabled=False),
        )
        application = KnowledgeApplication(
            settings,
            repository=repository,
            embedder=embedder,
            rewriter=ScriptedRewriter([]),
            minio_probe=lambda: True,
        )
        response = await application.readyz(None)
        assert response.status_code == 200
        assert json.loads(response.body)["checks"]["minio"] == "ok"
        failing = KnowledgeApplication(
            settings,
            repository=repository,
            embedder=embedder,
            rewriter=ScriptedRewriter([]),
            minio_probe=lambda: False,
        )
        response = await failing.readyz(None)
        assert response.status_code == 503
        assert json.loads(response.body)["checks"]["minio"] == "error"

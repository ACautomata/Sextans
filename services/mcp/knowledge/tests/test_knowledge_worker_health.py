from __future__ import annotations

import urllib.error
import urllib.request

from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.worker.ingest_worker import IngestWorker, IngestWorkerStatus
from knowledge_support import ScriptedTokenEmbedder
from sextans.common import HealthEndpoint, HealthProbe, ServiceMetrics


class EmptyPendingRepository:
    async def list_pending_documents(self, limit: int):
        return []


class TestKnowledgeWorkerHealth:
    def _get_url(self, url: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_worker_status_reports_readiness_and_queue_depth(self) -> None:
        metrics = ServiceMetrics(service="knowledge-ingest")
        status = IngestWorkerStatus(metrics)
        probe = HealthProbe(service="knowledge-ingest", metrics=metrics, readiness=status.readiness)
        code, payload = probe.readiness_response()
        assert code == 503
        assert payload["checks"]["worker"] == "error"

        status.mark_ready(pending=3)
        code, payload = probe.readiness_response()
        assert code == 200
        assert payload["checks"]["worker"] == "ok"
        assert (
            'sextans_queue_depth{queue="knowledge_ingest",service="knowledge-ingest"} 3.0'
            in metrics.render()
        )

        status.mark_error(RuntimeError("db down"))
        code, payload = probe.readiness_response()
        assert code == 503
        assert payload["checks"]["worker"] == "error"

    async def test_ingest_worker_updates_status_with_pending_count(self) -> None:
        metrics = ServiceMetrics(service="knowledge-ingest")
        status = IngestWorkerStatus(metrics)
        worker = IngestWorker(
            EmptyPendingRepository(),
            InMemoryObjectStore(),
            KnowledgeParserRegistry.create(),
            Chunker(),
            ScriptedTokenEmbedder(),
            status=status,
        )
        processed = await worker.process_once()
        assert processed == 0
        assert status.ready is True
        assert (
            'sextans_queue_depth{queue="knowledge_ingest",service="knowledge-ingest"} 0.0'
            in metrics.render()
        )

    def test_worker_health_endpoint_serves_health_ready_and_metrics(self) -> None:
        metrics = ServiceMetrics(service="knowledge-ingest")
        status = IngestWorkerStatus(metrics)
        status.mark_ready(pending=2)
        probe = HealthProbe(service="knowledge-ingest", metrics=metrics, readiness=status.readiness)
        endpoint = HealthEndpoint(probe, host="127.0.0.1", port=0).start()
        try:
            assert self._get_url(f"{endpoint.base_url}/healthz")[0] == 200
            code, body = self._get_url(f"{endpoint.base_url}/readyz")
            assert code == 200
            assert "worker" in body
            code, body = self._get_url(f"{endpoint.base_url}/metrics")
            assert code == 200
            assert 'sextans_queue_depth{queue="knowledge_ingest"' in body
        finally:
            endpoint.stop()

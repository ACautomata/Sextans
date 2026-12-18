from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta

from sextans_common import DatabaseUrl, HealthEndpoint, HealthProbe, LoggingSetup, ServiceMetrics
from sextans_llm_provider import LLMProvider, ModelPurpose

from knowledge.adapter.db.postgres import PostgresKnowledgeRepository
from knowledge.adapter.embedding.provider import ProviderEmbedder
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.minio import MinioObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.embedding import TextEmbedder
from knowledge.application.knowledge.ingest import IngestDocument
from knowledge.application.knowledge.object_store import ObjectStore
from knowledge.application.knowledge.parser import ParserRegistry
from knowledge.application.knowledge.repository import KnowledgeRepository
from knowledge.config import Settings

logger = logging.getLogger(__name__)
PURGE_INTERVAL_SECONDS = 3600.0


class IngestWorkerStatus:
    """Tracks ingest worker loop health and pending queue depth for probes."""

    def __init__(self, metrics: ServiceMetrics) -> None:
        self._metrics = metrics
        self._ready = False
        self._last_error: str | None = None

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def mark_ready(self, pending: int) -> None:
        self._ready = True
        self._last_error = None
        self._metrics.set_queue_depth("knowledge_ingest", pending)

    def mark_error(self, error: Exception) -> None:
        self._ready = False
        self._last_error = str(error)

    def readiness(self) -> dict[str, str]:
        return {"worker": "ok" if self._ready else "error"}


class IngestWorker:
    """Single-replica worker: indexes pending documents and purges expired retrieval logs."""

    def __init__(
        self,
        repository: KnowledgeRepository,
        object_store: ObjectStore,
        parser_registry: ParserRegistry,
        chunker: Chunker,
        embedder: TextEmbedder,
        *,
        retention_days: int = 90,
        poll_interval: float = 2.0,
        batch_size: int = 10,
        status: IngestWorkerStatus | None = None,
    ) -> None:
        self._repository = repository
        self._object_store = object_store
        self._parser_registry = parser_registry
        self._chunker = chunker
        self._embedder = embedder
        self._retention_days = retention_days
        self._poll_interval = poll_interval
        self._batch_size = batch_size
        self._status = status

    async def process_once(self) -> int:
        documents = await self._repository.list_pending_documents(self._batch_size)
        if self._status is not None:
            self._status.mark_ready(len(documents))
        ingest = IngestDocument(
            self._repository,
            self._object_store,
            self._parser_registry,
            self._chunker,
            self._embedder,
        )
        processed = 0
        for document in documents:
            try:
                result = await ingest.index_document(document)
                logger.info("indexed document %s: %s", document.id, result.summary)
            except Exception:
                logger.exception("failed to index document %s", document.id)
            processed += 1
        return processed

    async def purge_expired(self) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=self._retention_days)
        return await self._repository.purge_retrieval_log(cutoff)

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        last_purge = 0.0
        while stop_event is None or not stop_event.is_set():
            try:
                processed = await self.process_once()
            except Exception as exc:
                if self._status is not None:
                    self._status.mark_error(exc)
                logger.exception("ingest worker loop error")
                await asyncio.sleep(self._poll_interval)
                continue
            now = time.monotonic()
            if now - last_purge >= PURGE_INTERVAL_SECONDS:
                purged = await self.purge_expired()
                if purged:
                    logger.info("purged %s expired retrieval log rows", purged)
                last_purge = now
            if processed == 0:
                await asyncio.sleep(self._poll_interval)


class IngestWorkerCommand:
    """CLI entrypoint for the ingest worker container."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="知识库入库 worker")
        parser.add_argument("--once", action="store_true", help="处理一轮后退出")
        parser.add_argument("--poll-interval", type=float, default=2.0)
        parser.add_argument("--database-url", default=None)
        parser.add_argument(
            "--health-port", type=int, default=int(os.environ.get("WORKER_PORT", "8010"))
        )
        args = parser.parse_args(self._argv)
        LoggingSetup.configure_from_env("knowledge-ingest")
        settings = Settings.from_env()
        database_url = args.database_url or settings.database_url
        asyncio.run(
            self._execute(
                settings,
                args.once,
                args.poll_interval,
                DatabaseUrl.conninfo(database_url, "mcp_knowledge", include_public=True),
                args.health_port,
            )
        )
        return 0

    @staticmethod
    async def _execute(
        settings: Settings,
        once: bool,
        poll_interval: float,
        conninfo: str,
        health_port: int = 8010,
    ) -> None:
        repository = await PostgresKnowledgeRepository.connect(conninfo)
        provider = LLMProvider.from_settings(settings.llm)
        metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "knowledge-ingest"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        status = IngestWorkerStatus(metrics)
        endpoint: HealthEndpoint | None = None
        if not once:
            probe = HealthProbe(
                service=os.environ.get("SERVICE_NAME", "knowledge-ingest"),
                metrics=metrics,
                readiness=status.readiness,
            )
            endpoint = HealthEndpoint(probe, host="0.0.0.0", port=health_port).start()
        try:
            embedder = ProviderEmbedder(provider.embedding_model(ModelPurpose.EMBEDDING))
            object_store = MinioObjectStore(
                settings.storage.minio_endpoint,
                settings.storage.minio_access_key,
                settings.storage.minio_secret_key,
                settings.storage.minio_bucket,
                settings.storage.minio_secure,
            )
            object_store.ensure_bucket()
            worker = IngestWorker(
                repository,
                object_store,
                KnowledgeParserRegistry.create(),
                Chunker(),
                embedder,
                retention_days=settings.retrieval.retrieval_log_retention_days,
                poll_interval=poll_interval,
                status=status,
            )
            if once:
                await worker.process_once()
                await worker.purge_expired()
            else:
                await worker.run_forever()
        finally:
            if endpoint is not None:
                endpoint.stop()
            await provider.aclose()
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return IngestWorkerCommand(argv).run()

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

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
from knowledge.config import DatabaseUrl, Settings

logger = logging.getLogger(__name__)
PURGE_INTERVAL_SECONDS = 3600.0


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
    ) -> None:
        self._repository = repository
        self._object_store = object_store
        self._parser_registry = parser_registry
        self._chunker = chunker
        self._embedder = embedder
        self._retention_days = retention_days
        self._poll_interval = poll_interval
        self._batch_size = batch_size

    async def process_once(self) -> int:
        documents = await self._repository.list_pending_documents(self._batch_size)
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
            processed = await self.process_once()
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
        args = parser.parse_args(self._argv)
        logging.basicConfig(level=logging.INFO)
        settings = Settings.from_env()
        database_url = args.database_url or settings.database_url
        asyncio.run(
            self._execute(
                settings,
                args.once,
                args.poll_interval,
                DatabaseUrl.conninfo(database_url),
            )
        )
        return 0

    @staticmethod
    async def _execute(
        settings: Settings, once: bool, poll_interval: float, conninfo: str
    ) -> None:
        repository = await PostgresKnowledgeRepository.connect(conninfo)
        provider = LLMProvider.from_settings(settings.llm)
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
            )
            if once:
                await worker.process_once()
                await worker.purge_expired()
            else:
                await worker.run_forever()
        finally:
            await provider.aclose()
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return IngestWorkerCommand(argv).run()

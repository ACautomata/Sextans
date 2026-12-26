from __future__ import annotations

import argparse
import asyncio
from uuid import UUID

from sextans.common import DatabaseUrl
from sextans.contracts import CorpusVisibility, SourceType
from sextans.llm.provider import LLMProvider, ModelPurpose

from knowledge.adapter.db.postgres import PostgresKnowledgeRepository
from knowledge.adapter.embedding.provider import ProviderEmbedder
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.minio import MinioObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from knowledge.application.knowledge.model import InvalidKnowledgeSource
from knowledge.config import Settings


class ImportDocumentsCommand:
    """CLI: import a document into a corpus (parse, chunk, embed, index or defer to worker)."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="导入文档到知识库")
        parser.add_argument("--tenant-id", required=True, help="租户 UUID")
        parser.add_argument("--corpus", required=True, help="语料库名称")
        parser.add_argument(
            "--source-type",
            required=True,
            choices=[item.value for item in SourceType],
            help="语料类型：literature / patent / internal_report",
        )
        parser.add_argument(
            "--visibility",
            default=CorpusVisibility.TENANT.value,
            choices=[item.value for item in CorpusVisibility],
        )
        parser.add_argument("--allowed-role", action="append", default=[])
        parser.add_argument("--file", required=True, help="待导入文档路径")
        parser.add_argument("--title", default=None)
        parser.add_argument("--authors", default=None)
        parser.add_argument("--year", type=int, default=None)
        parser.add_argument("--identifier", default=None, help="DOI / 专利号 / 内部编号")
        parser.add_argument("--source-url", default=None)
        parser.add_argument("--metadata", action="append", default=[], help="附加元数据 key=value")
        parser.add_argument(
            "--defer", action="store_true", help="只登记为待处理，由 ingest worker 索引"
        )
        parser.add_argument("--database-url", default=None)
        args = parser.parse_args(self._argv)
        settings = Settings.from_env()
        database_url = args.database_url or settings.database_url
        try:
            result = asyncio.run(
                self._execute(
                    settings,
                    UUID(args.tenant_id),
                    CorpusSpec(
                        name=args.corpus,
                        source_type=SourceType(args.source_type),
                        visibility=CorpusVisibility(args.visibility),
                        allowed_roles=tuple(args.allowed_role),
                    ),
                    args.file,
                    DocumentMetadata(
                        title=args.title,
                        authors=args.authors,
                        year=args.year,
                        identifier=args.identifier,
                        source_url=args.source_url,
                        metadata=self._parse_metadata(args.metadata),
                    ),
                    process_now=not args.defer,
                    conninfo=DatabaseUrl.conninfo(
                        database_url, "mcp_knowledge", include_public=True
                    ),
                )
            )
        except (InvalidKnowledgeSource, ValueError) as exc:
            print(f"导入失败：{exc}")
            return 1
        print(result.summary)
        return 0

    @staticmethod
    def _parse_metadata(items: list[str]) -> dict[str, str]:
        metadata: dict[str, str] = {}
        for item in items:
            key, separator, value = item.partition("=")
            if not separator or not key.strip():
                raise ValueError(f"元数据格式应为 key=value：{item}")
            metadata[key.strip()] = value.strip()
        return metadata

    @staticmethod
    async def _execute(
        settings: Settings,
        tenant_id: UUID,
        corpus_spec: CorpusSpec,
        source: str,
        metadata: DocumentMetadata,
        process_now: bool,
        conninfo: str,
    ) -> object:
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
            return await IngestDocument(
                repository,
                object_store,
                KnowledgeParserRegistry.create(),
                Chunker(),
                embedder,
            ).execute(tenant_id, corpus_spec, source, metadata, process_now=process_now)
        finally:
            await provider.aclose()
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return ImportDocumentsCommand(argv).run()

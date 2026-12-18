from __future__ import annotations

import argparse
import asyncio
from uuid import UUID

from sextans_common import DatabaseUrl

from knowledge.adapter.db.postgres import PostgresKnowledgeRepository
from knowledge.application.knowledge.ingest import ArchiveDocument
from knowledge.application.knowledge.model import InvalidKnowledgeSource
from knowledge.config import Settings


class ArchiveDocumentCommand:
    """CLI: take documents off the shelf (下架) by document id or identifier."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="下架知识库文档")
        parser.add_argument("--tenant-id", required=True, help="租户 UUID")
        parser.add_argument("--document-id", default=None)
        parser.add_argument("--identifier", default=None, help="DOI / 专利号 / 内部编号")
        parser.add_argument("--corpus", default=None, help="限定语料库名称")
        parser.add_argument("--database-url", default=None)
        args = parser.parse_args(self._argv)
        if not args.document_id and not args.identifier:
            print("下架失败：需要提供 --document-id 或 --identifier")
            return 1
        settings = Settings.from_env()
        database_url = args.database_url or settings.database_url
        try:
            result = asyncio.run(
                self._execute(
                    UUID(args.tenant_id),
                    args.document_id,
                    args.identifier,
                    args.corpus,
                    DatabaseUrl.conninfo(database_url, "mcp_knowledge", include_public=True),
                )
            )
        except (InvalidKnowledgeSource, ValueError) as exc:
            print(f"下架失败：{exc}")
            return 1
        print(result.summary)
        return 0

    @staticmethod
    async def _execute(
        tenant_id: UUID,
        document_id: str | None,
        identifier: str | None,
        corpus_name: str | None,
        conninfo: str,
    ) -> object:
        repository = await PostgresKnowledgeRepository.connect(conninfo)
        try:
            return await ArchiveDocument(repository).execute(
                tenant_id,
                document_id=document_id,
                identifier=identifier,
                corpus_name=corpus_name,
            )
        finally:
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return ArchiveDocumentCommand(argv).run()

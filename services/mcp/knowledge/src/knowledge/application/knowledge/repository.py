from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from knowledge.application.knowledge.model import (
    ChunkRecord,
    Corpus,
    Document,
    RetrievalLogEntry,
    RetrievedChunk,
    SearchCriteria,
)


class KnowledgeRepository(Protocol):
    async def list_corpora(self, tenant_id: UUID, role: str | None) -> list[Corpus]: ...

    async def list_all_corpora(self, tenant_id: UUID) -> list[Corpus]: ...

    async def list_documents(self, tenant_id: UUID, corpus_id: UUID) -> list[Document]: ...

    async def find_corpus_by_name(self, tenant_id: UUID, name: str) -> Corpus | None: ...

    async def get_corpus(self, tenant_id: UUID, corpus_id: UUID) -> Corpus | None: ...

    async def create_corpus(self, corpus: Corpus) -> None: ...

    async def update_corpus_count(
        self, tenant_id: UUID, corpus_id: UUID, count: int, now: datetime
    ) -> None: ...

    async def count_indexed_documents(self, tenant_id: UUID, corpus_id: UUID) -> int: ...

    async def find_document_by_hash(
        self, tenant_id: UUID, corpus_id: UUID, file_hash: str
    ) -> Document | None: ...

    async def get_document(self, tenant_id: UUID, document_id: UUID) -> Document | None: ...

    async def find_documents_by_identity(
        self, tenant_id: UUID, corpus_id: UUID, identifier: str | None, title: str
    ) -> list[Document]: ...

    async def find_documents_by_identifier(
        self, tenant_id: UUID, identifier: str, corpus_name: str | None
    ) -> list[Document]: ...

    async def create_document(self, document: Document) -> None: ...

    async def update_document(
        self,
        tenant_id: UUID,
        document_id: UUID,
        status: str,
        metadata: dict[str, Any],
        title: str | None,
        now: datetime,
    ) -> None: ...

    async def archive_documents(
        self, tenant_id: UUID, document_ids: Sequence[UUID], now: datetime
    ) -> int: ...

    async def replace_chunks(
        self, tenant_id: UUID, document_id: UUID, chunks: Sequence[ChunkRecord]
    ) -> None: ...

    async def list_pending_documents(self, limit: int) -> list[Document]: ...

    async def search(
        self,
        tenant_id: UUID,
        role: str | None,
        criteria: SearchCriteria,
        query_embedding: Sequence[float],
        candidate_limit: int,
        min_similarity: float = 0.0,
    ) -> list[RetrievedChunk]: ...

    async def get_passage(
        self, tenant_id: UUID, role: str | None, passage_id: UUID
    ) -> RetrievedChunk | None: ...

    async def record_retrieval(self, entry: RetrievalLogEntry) -> None: ...

    async def purge_retrieval_log(self, older_than: datetime) -> int: ...

    async def ping(self) -> bool: ...


class RepositoryHandle:
    """Late-bound repository so the MCP server can be built before the DB pool opens."""

    def __init__(self, repository: KnowledgeRepository | None = None) -> None:
        self._repository = repository

    def set(self, repository: KnowledgeRepository) -> None:
        self._repository = repository

    def clear(self) -> None:
        self._repository = None

    @property
    def initialized(self) -> bool:
        return self._repository is not None

    @property
    def current(self) -> KnowledgeRepository:
        if self._repository is None:
            raise RuntimeError("knowledge repository is not initialized")
        return self._repository

    async def list_corpora(self, tenant_id: UUID, role: str | None) -> list[Corpus]:
        return await self.current.list_corpora(tenant_id, role)

    async def list_all_corpora(self, tenant_id: UUID) -> list[Corpus]:
        return await self.current.list_all_corpora(tenant_id)

    async def list_documents(self, tenant_id: UUID, corpus_id: UUID) -> list[Document]:
        return await self.current.list_documents(tenant_id, corpus_id)

    async def find_corpus_by_name(self, tenant_id: UUID, name: str) -> Corpus | None:
        return await self.current.find_corpus_by_name(tenant_id, name)

    async def get_corpus(self, tenant_id: UUID, corpus_id: UUID) -> Corpus | None:
        return await self.current.get_corpus(tenant_id, corpus_id)

    async def create_corpus(self, corpus: Corpus) -> None:
        await self.current.create_corpus(corpus)

    async def update_corpus_count(
        self, tenant_id: UUID, corpus_id: UUID, count: int, now: datetime
    ) -> None:
        await self.current.update_corpus_count(tenant_id, corpus_id, count, now)

    async def count_indexed_documents(self, tenant_id: UUID, corpus_id: UUID) -> int:
        return await self.current.count_indexed_documents(tenant_id, corpus_id)

    async def find_document_by_hash(
        self, tenant_id: UUID, corpus_id: UUID, file_hash: str
    ) -> Document | None:
        return await self.current.find_document_by_hash(tenant_id, corpus_id, file_hash)

    async def get_document(self, tenant_id: UUID, document_id: UUID) -> Document | None:
        return await self.current.get_document(tenant_id, document_id)

    async def find_documents_by_identity(
        self, tenant_id: UUID, corpus_id: UUID, identifier: str | None, title: str
    ) -> list[Document]:
        return await self.current.find_documents_by_identity(
            tenant_id, corpus_id, identifier, title
        )

    async def find_documents_by_identifier(
        self, tenant_id: UUID, identifier: str, corpus_name: str | None
    ) -> list[Document]:
        return await self.current.find_documents_by_identifier(
            tenant_id, identifier, corpus_name
        )

    async def create_document(self, document: Document) -> None:
        await self.current.create_document(document)

    async def update_document(
        self,
        tenant_id: UUID,
        document_id: UUID,
        status: str,
        metadata: dict[str, Any],
        title: str | None,
        now: datetime,
    ) -> None:
        await self.current.update_document(
            tenant_id, document_id, status, metadata, title, now
        )

    async def archive_documents(
        self, tenant_id: UUID, document_ids: Sequence[UUID], now: datetime
    ) -> int:
        return await self.current.archive_documents(tenant_id, document_ids, now)

    async def replace_chunks(
        self, tenant_id: UUID, document_id: UUID, chunks: Sequence[ChunkRecord]
    ) -> None:
        await self.current.replace_chunks(tenant_id, document_id, chunks)

    async def list_pending_documents(self, limit: int) -> list[Document]:
        return await self.current.list_pending_documents(limit)

    async def search(
        self,
        tenant_id: UUID,
        role: str | None,
        criteria: SearchCriteria,
        query_embedding: Sequence[float],
        candidate_limit: int,
        min_similarity: float = 0.0,
    ) -> list[RetrievedChunk]:
        return await self.current.search(
            tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity
        )

    async def get_passage(
        self, tenant_id: UUID, role: str | None, passage_id: UUID
    ) -> RetrievedChunk | None:
        return await self.current.get_passage(tenant_id, role, passage_id)

    async def record_retrieval(self, entry: RetrievalLogEntry) -> None:
        await self.current.record_retrieval(entry)

    async def purge_retrieval_log(self, older_than: datetime) -> int:
        return await self.current.purge_retrieval_log(older_than)

    async def ping(self) -> bool:
        return await self.current.ping()

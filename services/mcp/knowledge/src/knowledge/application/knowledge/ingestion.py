from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from sextans.contracts import CorpusVisibility, SourceType

from knowledge.application.knowledge.embedding import TextEmbedder
from knowledge.application.knowledge.ingest import (
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from knowledge.application.knowledge.model import (
    Corpus,
    CorpusNotFound,
    Document,
    InvalidKnowledgeSource,
)
from knowledge.application.knowledge.object_store import ObjectStore
from knowledge.application.knowledge.parser import ParserRegistry
from knowledge.application.knowledge.repository import KnowledgeRepository


@dataclass(frozen=True)
class IngestionCollaborators:
    """Storage, parser and embedder wiring shared with the internal ingestion API."""

    object_store: ObjectStore
    parser_registry: ParserRegistry
    embedder: TextEmbedder


@dataclass(frozen=True)
class CorpusRequest:
    """Target corpus for an ingestion: an existing corpus id or a new internal report corpus."""

    corpus_id: UUID | None = None
    name: str | None = None
    visibility: CorpusVisibility = CorpusVisibility.TENANT
    allowed_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class IncomingDocument:
    """One uploaded document handed to the knowledge service for registration."""

    filename: str
    content: bytes
    title: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RegisteredDocument:
    document: Document
    status: str
    reason: str | None = None


@dataclass(frozen=True)
class IngestionReceipt:
    corpus: Corpus
    documents: tuple[RegisteredDocument, ...]


class RegisterDocuments:
    """Registers pending documents (and the target corpus when absent) for async indexing."""

    def __init__(
        self,
        ingest: IngestDocument,
        repository: KnowledgeRepository,
        parser_registry: ParserRegistry,
    ) -> None:
        self._ingest = ingest
        self._repository = repository
        self._parser_registry = parser_registry

    async def execute(
        self,
        tenant_id: UUID,
        corpus_request: CorpusRequest,
        documents: tuple[IncomingDocument, ...],
    ) -> IngestionReceipt:
        if not documents:
            raise InvalidKnowledgeSource("至少需要一份文档")
        spec = await self._resolve_spec(tenant_id, corpus_request)
        for document in documents:
            self._validate(document)
        registered: list[RegisteredDocument] = []
        for document in documents:
            metadata = DocumentMetadata(
                title=document.title, metadata=dict(document.metadata)
            )
            result = await self._ingest.ingest_bytes(
                tenant_id,
                spec,
                document.filename,
                document.content,
                metadata,
                process_now=False,
            )
            registered.append(
                RegisteredDocument(
                    document=result.document, status=result.status, reason=result.reason
                )
            )
        corpus = await self._repository.find_corpus_by_name(tenant_id, spec.name)
        if corpus is None:
            raise InvalidKnowledgeSource("语料库登记失败")
        return IngestionReceipt(corpus=corpus, documents=tuple(registered))

    async def _resolve_spec(self, tenant_id: UUID, request: CorpusRequest) -> CorpusSpec:
        if request.corpus_id is not None:
            corpus = await self._repository.get_corpus(tenant_id, request.corpus_id)
            if corpus is None:
                raise CorpusNotFound("未找到该语料库")
            return CorpusSpec(
                name=corpus.name,
                source_type=corpus.source_type,
                visibility=corpus.visibility,
                allowed_roles=corpus.allowed_roles,
            )
        name = (request.name or "").strip()
        if not name:
            raise InvalidKnowledgeSource("需要指定已有语料库或新建语料库名称")
        if (
            request.visibility is CorpusVisibility.RESTRICTED
            and not request.allowed_roles
        ):
            raise InvalidKnowledgeSource("受限语料库需要至少一个允许角色")
        return CorpusSpec(
            name=name,
            source_type=SourceType.INTERNAL_REPORT,
            visibility=request.visibility,
            allowed_roles=request.allowed_roles,
        )

    def _validate(self, document: IncomingDocument) -> None:
        if not document.filename.strip():
            raise InvalidKnowledgeSource("文件名不能为空")
        if not document.content:
            raise InvalidKnowledgeSource(f"文档内容为空：{document.filename}")
        self._parser_registry.parser_for(Path(document.filename))


class ListAdminCorpora:
    """Lists every corpus of a tenant, including restricted ones, for the admin portal."""

    def __init__(self, repository: KnowledgeRepository) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID) -> list[Corpus]:
        return await self._repository.list_all_corpora(tenant_id)


class ListCorpusDocuments:
    """Lists every document of a corpus regardless of status, for the admin portal."""

    def __init__(self, repository: KnowledgeRepository) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID, corpus_id: UUID) -> list[Document]:
        corpus = await self._repository.get_corpus(tenant_id, corpus_id)
        if corpus is None:
            raise CorpusNotFound("未找到该语料库")
        return await self._repository.list_documents(tenant_id, corpus_id)


__all__ = [
    "CorpusRequest",
    "IngestionCollaborators",
    "IncomingDocument",
    "IngestionReceipt",
    "ListAdminCorpora",
    "ListCorpusDocuments",
    "RegisterDocuments",
    "RegisteredDocument",
]

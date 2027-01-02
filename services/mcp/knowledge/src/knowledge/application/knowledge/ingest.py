from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import CorpusVisibility, SourceType

from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.embedding import TextEmbedder
from knowledge.application.knowledge.model import (
    ChunkRecord,
    Corpus,
    Document,
    DocumentNotFound,
    EmbeddingDimensionMismatch,
    InvalidKnowledgeSource,
)
from knowledge.application.knowledge.object_store import ObjectStore
from knowledge.application.knowledge.parser import ParsedDocument, ParserRegistry
from knowledge.application.knowledge.repository import KnowledgeRepository

EMBEDDING_DIMENSION = 1024
EMBED_BATCH_SIZE = 32
ERROR_MESSAGE_LIMIT = 300


@dataclass(frozen=True)
class CorpusSpec:
    name: str
    source_type: SourceType
    visibility: CorpusVisibility = CorpusVisibility.TENANT
    allowed_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocumentMetadata:
    title: str | None = None
    authors: str | None = None
    year: int | None = None
    identifier: str | None = None
    source_url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IngestResult:
    status: str
    document: Document
    chunks: int = 0
    reason: str | None = None
    summary: str = ""


@dataclass(frozen=True)
class ArchiveResult:
    archived: int
    summary: str


class IngestDocument:
    """Imports a document: dedupe by hash, version, store objects, parse, chunk, embed, index."""

    def __init__(
        self,
        repository: KnowledgeRepository,
        object_store: ObjectStore,
        parser_registry: ParserRegistry,
        chunker: Chunker,
        embedder: TextEmbedder,
    ) -> None:
        self._repository = repository
        self._object_store = object_store
        self._parser_registry = parser_registry
        self._chunker = chunker
        self._embedder = embedder

    async def execute(
        self,
        tenant_id: UUID,
        corpus_spec: CorpusSpec,
        source_path: str | Path,
        metadata: DocumentMetadata | None = None,
        *,
        process_now: bool = True,
    ) -> IngestResult:
        path = Path(source_path)
        if not path.is_file():
            raise InvalidKnowledgeSource(f"导入文件不存在：{source_path}")
        return await self.ingest_bytes(
            tenant_id,
            corpus_spec,
            path.name,
            path.read_bytes(),
            metadata,
            process_now=process_now,
        )

    async def ingest_bytes(
        self,
        tenant_id: UUID,
        corpus_spec: CorpusSpec,
        filename: str,
        data: bytes,
        metadata: DocumentMetadata | None = None,
        *,
        process_now: bool = True,
    ) -> IngestResult:
        metadata = metadata or DocumentMetadata()
        if not corpus_spec.name.strip():
            raise InvalidKnowledgeSource("语料库名称不能为空")
        path = Path(filename)
        if not path.name or not filename.strip():
            raise InvalidKnowledgeSource("文件名不能为空")
        file_hash = hashlib.sha256(data).hexdigest()
        now = datetime.now(UTC)
        corpus = await self._ensure_corpus(tenant_id, corpus_spec, now)
        existing = await self._repository.find_document_by_hash(
            tenant_id, corpus.id, file_hash
        )
        if existing is not None:
            return IngestResult(
                status="skipped",
                document=existing,
                reason="duplicate",
                summary=f"文档「{existing.title}」已存在，跳过重复导入",
            )
        title = metadata.title.strip() if metadata.title else path.stem
        title_inferred = not (metadata.title and metadata.title.strip())
        siblings = await self._repository.find_documents_by_identity(
            tenant_id, corpus.id, metadata.identifier, title
        )
        version = max((item.version for item in siblings), default=0) + 1
        if siblings:
            await self._repository.archive_documents(
                tenant_id, [item.id for item in siblings], now
            )
            await self._refresh_corpus_count(tenant_id, corpus.id, now)
        document_id = Uuid7.new()
        object_key = (
            f"corpus/{tenant_id}/{corpus.id}/{document_id}/original{path.suffix.lower()}"
        )
        await self._object_store.put(
            object_key, data, content_type=self._content_type(path.suffix.lower())
        )
        document = Document(
            id=document_id,
            tenant_id=tenant_id,
            corpus_id=corpus.id,
            title=title,
            authors=metadata.authors,
            year=metadata.year,
            identifier=metadata.identifier,
            source_url=metadata.source_url,
            object_key=object_key,
            file_hash=file_hash,
            status="pending",
            version=version,
            metadata={
                **metadata.metadata,
                "filename": path.name,
                "title_inferred": title_inferred,
            },
            created_at=now,
            updated_at=now,
        )
        await self._repository.create_document(document)
        if not process_now:
            return IngestResult(
                status="pending",
                document=document,
                summary=f"文档「{title}」已加入待处理队列（版本 {version}）",
            )
        return await self.index_document(document, data=data)

    async def index_document(
        self, document: Document, data: bytes | None = None
    ) -> IngestResult:
        try:
            return await self._index(document, data)
        except Exception as exc:
            await self._mark_failed(document, exc)
            raise

    async def _index(self, document: Document, data: bytes | None) -> IngestResult:
        payload = data
        if payload is None:
            if not document.object_key:
                raise InvalidKnowledgeSource("文档缺少对象存储位置")
            payload = await self._object_store.get(document.object_key)
        filename = str(document.metadata.get("filename") or "document")
        parsed = await asyncio.to_thread(self._parse_bytes, payload, filename)
        parsed_key = (
            f"corpus/{document.tenant_id}/{document.corpus_id}/{document.id}/parsed.json"
        )
        await self._object_store.put(
            parsed_key,
            self._serialize_parsed(parsed),
            content_type="application/json",
        )
        metadata = {
            **document.metadata,
            "parsed_object_key": parsed_key,
            "page_count": parsed.metadata.get("page_count"),
        }
        metadata = {key: value for key, value in metadata.items() if value is not None}
        title = (
            parsed.title
            if document.metadata.get("title_inferred") and parsed.title
            else None
        )
        now = datetime.now(UTC)
        await self._repository.update_document(
            document.tenant_id, document.id, "parsed", metadata, title, now
        )
        drafts = self._chunker.chunk(parsed.blocks)
        if not drafts:
            raise InvalidKnowledgeSource("文档没有可切分的内容")
        vectors = await self._embed([draft.content for draft in drafts])
        records = [
            ChunkRecord(
                id=Uuid7.new(),
                tenant_id=document.tenant_id,
                document_id=document.id,
                corpus_id=document.corpus_id,
                chunk_index=draft.chunk_index,
                content=draft.content,
                locator=draft.locator,
                token_count=draft.token_count,
                embedding=vector,
                embedding_model=self._embedder.model_name,
                metadata=draft.metadata,
                created_at=now,
            )
            for draft, vector in zip(drafts, vectors, strict=True)
        ]
        await self._repository.replace_chunks(document.tenant_id, document.id, records)
        indexed_metadata = {
            **metadata,
            "chunk_count": len(records),
            "embedding_model": self._embedder.model_name,
        }
        await self._repository.update_document(
            document.tenant_id, document.id, "indexed", indexed_metadata, title, now
        )
        await self._refresh_corpus_count(document.tenant_id, document.corpus_id, now)
        indexed = Document(
            id=document.id,
            tenant_id=document.tenant_id,
            corpus_id=document.corpus_id,
            title=title or document.title,
            authors=document.authors,
            year=document.year,
            identifier=document.identifier,
            source_url=document.source_url,
            object_key=document.object_key,
            file_hash=document.file_hash,
            status="indexed",
            version=document.version,
            metadata=indexed_metadata,
            created_at=document.created_at,
            updated_at=now,
        )
        return IngestResult(
            status="indexed",
            document=indexed,
            chunks=len(records),
            summary=(
                f"已索引文档「{indexed.title}」共 {len(records)} 个片段"
                f"（版本 {indexed.version}）"
            ),
        )

    async def _mark_failed(self, document: Document, exc: Exception) -> None:
        message = str(exc)[:ERROR_MESSAGE_LIMIT] or exc.__class__.__name__
        metadata = {**document.metadata, "error": message}
        try:
            await self._repository.update_document(
                document.tenant_id,
                document.id,
                "failed",
                metadata,
                None,
                datetime.now(UTC),
            )
        except Exception:
            return

    async def _ensure_corpus(
        self, tenant_id: UUID, spec: CorpusSpec, now: datetime
    ) -> Corpus:
        existing = await self._repository.find_corpus_by_name(tenant_id, spec.name.strip())
        if existing is not None:
            return existing
        corpus = Corpus(
            id=Uuid7.new(),
            tenant_id=tenant_id,
            name=spec.name.strip(),
            source_type=spec.source_type,
            visibility=spec.visibility,
            allowed_roles=tuple(spec.allowed_roles),
            document_count=0,
            created_at=now,
            updated_at=now,
        )
        await self._repository.create_corpus(corpus)
        return corpus

    async def _refresh_corpus_count(
        self, tenant_id: UUID, corpus_id: UUID, now: datetime
    ) -> None:
        count = await self._repository.count_indexed_documents(tenant_id, corpus_id)
        await self._repository.update_corpus_count(tenant_id, corpus_id, count, now)

    async def _embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        vectors: list[tuple[float, ...]] = []
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            batch = texts[start : start + EMBED_BATCH_SIZE]
            embedded = await self._embedder.embed(batch)
            if len(embedded) != len(batch):
                raise EmbeddingDimensionMismatch(EMBEDDING_DIMENSION, len(embedded))
            for vector in embedded:
                if len(vector) != EMBEDDING_DIMENSION:
                    raise EmbeddingDimensionMismatch(EMBEDDING_DIMENSION, len(vector))
            vectors.extend(embedded)
        return vectors

    def _parse_bytes(self, data: bytes, filename: str) -> ParsedDocument:
        suffix = Path(filename).suffix.lower()
        with tempfile.TemporaryDirectory() as directory:
            temp_path = Path(directory) / f"document{suffix}"
            temp_path.write_bytes(data)
            return self._parser_registry.parse(temp_path)

    @staticmethod
    def _serialize_parsed(parsed: ParsedDocument) -> bytes:
        payload = {
            "title": parsed.title,
            "metadata": parsed.metadata,
            "blocks": [
                {
                    "text": block.text,
                    "kind": block.kind,
                    "locator": block.locator.to_dict(),
                }
                for block in parsed.blocks
            ],
        }
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _content_type(suffix: str) -> str:
        return {
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
            ".md": "text/markdown",
            ".markdown": "text/markdown",
            ".html": "text/html",
            ".htm": "text/html",
        }.get(suffix, "application/octet-stream")


class ArchiveDocument:
    """Takes documents off the shelf (下架) so they no longer appear in retrieval."""

    def __init__(self, repository: KnowledgeRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        tenant_id: UUID,
        *,
        document_id: str | UUID | None = None,
        identifier: str | None = None,
        corpus_name: str | None = None,
    ) -> ArchiveResult:
        documents = await self._resolve(tenant_id, document_id, identifier, corpus_name)
        active = [document for document in documents if document.status != "archived"]
        now = datetime.now(UTC)
        archived = await self._repository.archive_documents(
            tenant_id, [document.id for document in active], now
        )
        for corpus_id in {document.corpus_id for document in active}:
            count = await self._repository.count_indexed_documents(tenant_id, corpus_id)
            await self._repository.update_corpus_count(tenant_id, corpus_id, count, now)
        if archived == 0:
            return ArchiveResult(archived=0, summary="文档已处于下架状态")
        return ArchiveResult(archived=archived, summary=f"已下架 {archived} 份文档")

    async def _resolve(
        self,
        tenant_id: UUID,
        document_id: str | UUID | None,
        identifier: str | None,
        corpus_name: str | None,
    ) -> list[Document]:
        if document_id is not None:
            try:
                parsed_id = UUID(str(document_id))
            except ValueError as exc:
                raise InvalidKnowledgeSource(f"文档编号无效：{document_id}") from exc
            document = await self._repository.get_document(tenant_id, parsed_id)
            if document is None:
                raise DocumentNotFound("未找到该文档")
            return [document]
        if identifier:
            documents = await self._repository.find_documents_by_identifier(
                tenant_id, identifier, corpus_name
            )
            if not documents:
                raise DocumentNotFound(f"未找到标识为 {identifier} 的文档")
            return documents
        raise InvalidKnowledgeSource("需要提供文档编号或文献标识")


class RetryFailedDocument:
    """Re-enqueues a failed document for indexing by resetting it to pending."""

    def __init__(self, repository: KnowledgeRepository) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID, document_id: UUID) -> Document:
        document = await self._repository.get_document(tenant_id, document_id)
        if document is None:
            raise DocumentNotFound("未找到该文档")
        now = datetime.now(UTC)
        retried = document.retry(now)
        await self._repository.update_document(
            tenant_id, retried.id, retried.status, retried.metadata, None, now
        )
        return retried


__all__ = [
    "ArchiveDocument",
    "ArchiveResult",
    "CorpusSpec",
    "DocumentMetadata",
    "IngestDocument",
    "IngestResult",
    "RetryFailedDocument",
]

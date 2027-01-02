from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sextans.contracts import (
    CorpusRecord,
    CorpusVisibility,
    EvidenceCard,
    KnowledgeFilters,
    MCPErrorCode,
    PassageDetail,
    PassageLocator,
    SearchKnowledgeInput,
    SourceType,
)

EXCERPT_LENGTH = 240


class InvalidKnowledgeQuery(ValueError):
    """Raised when tool input violates the knowledge search contract."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.code = MCPErrorCode.INVALID_INPUT


class PassageNotFound(LookupError):
    def __init__(self, passage_id: str) -> None:
        super().__init__(passage_id)
        self.passage_id = passage_id


class InvalidKnowledgeSource(ValueError):
    """Raised when an imported document cannot be read or parsed."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ScannedDocumentUnsupported(InvalidKnowledgeSource):
    """Raised when a document needs OCR, which is left for a future parser."""


class CorpusNotFound(InvalidKnowledgeSource):
    """Raised when an ingestion targets a corpus the tenant does not own."""


class DocumentNotFound(InvalidKnowledgeSource):
    """Raised when a document operation targets a document the tenant does not own."""


class DocumentNotRetryable(InvalidKnowledgeSource):
    """Raised when retrying a document that is not in the failed state."""


class EmbeddingDimensionMismatch(ValueError):
    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"embedding dimension {actual} does not match expected {expected}")
        self.expected = expected
        self.actual = actual


@dataclass(frozen=True)
class Locator:
    """Traceable position of a passage inside its source document."""

    page: int | None = None
    section: str | None = None
    sheet: str | None = None
    row_start: int | None = None
    row_end: int | None = None
    paragraph: int | None = None

    def to_dict(self) -> dict[str, Any]:
        values = {
            "page": self.page,
            "section": self.section,
            "sheet": self.sheet,
            "row_start": self.row_start,
            "row_end": self.row_end,
            "paragraph": self.paragraph,
        }
        return {key: value for key, value in values.items() if value is not None}

    def to_contract(self) -> PassageLocator:
        return PassageLocator(**self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> Locator:
        if not data:
            return cls()
        return cls(
            page=data.get("page"),
            section=data.get("section"),
            sheet=data.get("sheet"),
            row_start=data.get("row_start"),
            row_end=data.get("row_end"),
            paragraph=data.get("paragraph"),
        )

    @classmethod
    def span(cls, first: Locator, last: Locator) -> Locator:
        """Locator covering a chunk that starts at ``first`` and ends at ``last``."""
        return cls(
            page=first.page,
            section=first.section,
            sheet=first.sheet,
            row_start=first.row_start,
            row_end=last.row_end if last.row_end is not None else last.row_start,
            paragraph=first.paragraph,
        )

    def describe(self) -> str:
        parts: list[str] = []
        if self.section:
            parts.append(self.section)
        if self.sheet:
            sheet = f"工作表「{self.sheet}」"
            if self.row_start is not None:
                end = self.row_end if self.row_end is not None else self.row_start
                sheet = f"{sheet}第 {self.row_start}–{end} 行" if end != self.row_start else (
                    f"{sheet}第 {self.row_start} 行"
                )
            parts.append(sheet)
        if self.page is not None:
            parts.append(f"第 {self.page} 页")
        if self.paragraph is not None and not self.section and not self.sheet:
            parts.append(f"第 {self.paragraph} 段")
        return " · ".join(parts)


@dataclass(frozen=True)
class Corpus:
    id: UUID
    tenant_id: UUID
    name: str
    source_type: SourceType
    visibility: CorpusVisibility
    allowed_roles: tuple[str, ...] = ()
    document_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Corpus:
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            source_type=SourceType(row["source_type"]),
            visibility=CorpusVisibility(row["visibility"]),
            allowed_roles=tuple(row["allowed_roles"] or ()),
            document_count=int(row["document_count"]),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
        )

    def visible_to(self, role: str | None) -> bool:
        if self.visibility is CorpusVisibility.TENANT:
            return True
        return role is not None and role in self.allowed_roles

    def to_record(self) -> CorpusRecord:
        return CorpusRecord(
            corpus_id=str(self.id),
            name=self.name,
            source_type=self.source_type,
            visibility=self.visibility,
            allowed_roles=list(self.allowed_roles),
            document_count=self.document_count,
        )


@dataclass(frozen=True)
class Document:
    id: UUID
    tenant_id: UUID
    corpus_id: UUID
    title: str
    authors: str | None
    year: int | None
    identifier: str | None
    source_url: str | None
    object_key: str | None
    file_hash: str
    status: str
    version: int
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Document:
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            corpus_id=row["corpus_id"],
            title=row["title"],
            authors=row.get("authors"),
            year=row.get("year"),
            identifier=row.get("identifier"),
            source_url=row.get("source_url"),
            object_key=row.get("object_key"),
            file_hash=row["file_hash"],
            status=row["status"],
            version=int(row["version"]),
            metadata=dict(row.get("metadata") or {}),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
        )

    @property
    def is_indexed(self) -> bool:
        return self.status == "indexed"

    def retry(self, now: datetime) -> Document:
        """Re-enqueue a failed document for indexing, clearing its failure reason."""
        if self.status != "failed":
            raise DocumentNotRetryable("只有失败的文档可以重试")
        metadata = {key: value for key, value in self.metadata.items() if key != "error"}
        return replace(self, status="pending", metadata=metadata, updated_at=now)


@dataclass(frozen=True)
class Chunk:
    id: UUID
    tenant_id: UUID
    document_id: UUID
    corpus_id: UUID
    chunk_index: int
    content: str
    locator: Locator
    token_count: int
    embedding_model: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Chunk:
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            document_id=row["document_id"],
            corpus_id=row["corpus_id"],
            chunk_index=int(row["chunk_index"]),
            content=row["content"],
            locator=Locator.from_dict(row.get("locator")),
            token_count=int(row["token_count"]),
            embedding_model=row.get("embedding_model"),
            metadata=dict(row.get("metadata") or {}),
            created_at=row.get("created_at"),
        )

    def excerpt(self, limit: int = EXCERPT_LENGTH) -> str:
        collapsed = " ".join(self.content.split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class ChunkDraft:
    chunk_index: int
    content: str
    locator: Locator
    token_count: int
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChunkRecord:
    """A chunk ready to persist, including its embedding vector."""

    id: UUID
    tenant_id: UUID
    document_id: UUID
    corpus_id: UUID
    chunk_index: int
    content: str
    locator: Locator
    token_count: int
    embedding: tuple[float, ...]
    embedding_model: str
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None


@dataclass(frozen=True)
class RetrievedChunk:
    """A chunk joined with its document and corpus, with raw rank positions."""

    chunk: Chunk
    document: Document
    corpus: Corpus
    vector_rank: int | None = None
    lexical_rank: int | None = None
    vector_score: float | None = None
    lexical_score: float | None = None

    def with_ranks(
        self,
        *,
        vector_rank: int | None,
        lexical_rank: int | None,
        vector_score: float | None,
        lexical_score: float | None,
    ) -> RetrievedChunk:
        return RetrievedChunk(
            chunk=self.chunk,
            document=self.document,
            corpus=self.corpus,
            vector_rank=vector_rank,
            lexical_rank=lexical_rank,
            vector_score=vector_score,
            lexical_score=lexical_score,
        )


@dataclass(frozen=True)
class ScoredPassage:
    chunk: Chunk
    document: Document
    corpus: Corpus
    score: float

    def to_evidence_card(self) -> EvidenceCard:
        return EvidenceCard(
            passage_id=str(self.chunk.id),
            corpus_id=str(self.corpus.id),
            source_type=self.corpus.source_type,
            title=self.document.title,
            authors_or_assignee=self.document.authors,
            year=self.document.year,
            identifier=self.document.identifier,
            locator=self.chunk.locator.to_contract(),
            excerpt=self.chunk.excerpt(),
            score=round(self.score, 4),
            url=self.document.source_url,
        )

    def to_detail(self) -> PassageDetail:
        return PassageDetail(
            passage_id=str(self.chunk.id),
            document_id=str(self.document.id),
            corpus_id=str(self.corpus.id),
            source_type=self.corpus.source_type,
            title=self.document.title,
            authors_or_assignee=self.document.authors,
            year=self.document.year,
            identifier=self.document.identifier,
            locator=self.chunk.locator.to_contract(),
            content=self.chunk.content,
            excerpt=self.chunk.excerpt(),
            url=self.document.source_url,
            metadata={
                **self.chunk.metadata,
                "document_version": self.document.version,
                "chunk_index": self.chunk.chunk_index,
                "token_count": self.chunk.token_count,
            },
        )


@dataclass(frozen=True)
class SearchCriteria:
    """Validated knowledge search request."""

    query: str
    corpus_ids: tuple[UUID, ...] | None
    source_types: tuple[SourceType, ...] | None
    filters: KnowledgeFilters | None
    top_k: int

    def __post_init__(self) -> None:
        if not self.query.strip():
            raise InvalidKnowledgeQuery("检索问题不能为空")
        self._validate_filters(self.filters)

    @classmethod
    def from_request(
        cls,
        query: Any,
        corpus_ids: Any = None,
        source_types: Any = None,
        filters: Any = None,
        top_k: Any = 8,
    ) -> SearchCriteria:
        payload: dict[str, Any] = {"query": query, "top_k": top_k}
        if corpus_ids is not None:
            payload["corpus_ids"] = corpus_ids
        if source_types is not None:
            payload["source_types"] = source_types
        if filters is not None:
            payload["filters"] = filters
        try:
            parsed = SearchKnowledgeInput.model_validate(payload)
        except ValidationError as exc:
            raise InvalidKnowledgeQuery(cls._describe(exc)) from exc
        stripped = parsed.query.strip()
        if not stripped:
            raise InvalidKnowledgeQuery("检索问题不能为空")
        cls._validate_filters(parsed.filters)
        parsed_corpora = cls._parse_corpus_ids(parsed.corpus_ids)
        return cls(
            query=stripped,
            corpus_ids=parsed_corpora,
            source_types=tuple(parsed.source_types) if parsed.source_types else None,
            filters=parsed.filters,
            top_k=parsed.top_k,
        )

    @staticmethod
    def _describe(exc: ValidationError) -> str:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first.get("loc", ())) or "参数"
        return f"查询参数不符合要求：{location} {first.get('msg', '')}".strip()

    @staticmethod
    def _validate_filters(filters: KnowledgeFilters | None) -> None:
        if filters is None:
            return
        if (
            filters.year_min is not None
            and filters.year_max is not None
            and filters.year_min > filters.year_max
        ):
            raise InvalidKnowledgeQuery("年份下限不能大于上限")

    @staticmethod
    def _parse_corpus_ids(raw: Sequence[str] | None) -> tuple[UUID, ...] | None:
        if not raw:
            return None
        parsed: list[UUID] = []
        for item in raw:
            try:
                parsed.append(UUID(str(item)))
            except ValueError as exc:
                raise InvalidKnowledgeQuery(f"语料库编号无效：{item}") from exc
        return tuple(parsed)


@dataclass(frozen=True)
class RetrievalLogEntry:
    id: UUID
    tenant_id: UUID
    query: str
    filters: dict[str, Any]
    top_k: int
    scores: list[dict[str, Any]]
    fallback: str | None
    duration_ms: int
    created_at: datetime

    def to_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "query": self.query,
            "filters": self.filters,
            "top_k": self.top_k,
            "scores": self.scores,
            "fallback": self.fallback,
            "duration_ms": self.duration_ms,
            "created_at": self.created_at,
        }

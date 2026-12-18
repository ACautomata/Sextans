from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sextans_contracts.version import SCHEMA_VERSION


class SourceType(StrEnum):
    """Corpus source type aligned with evidence cards."""

    LITERATURE = "literature"
    PATENT = "patent"
    INTERNAL_REPORT = "internal_report"


class CorpusVisibility(StrEnum):
    TENANT = "tenant"
    RESTRICTED = "restricted"


class PassageLocator(BaseModel):
    """Traceable original position of a passage (page / section / sheet / row)."""

    model_config = ConfigDict(extra="forbid")

    page: int | None = None
    section: str | None = None
    sheet: str | None = None
    row_start: int | None = None
    row_end: int | None = None
    paragraph: int | None = None


class CorpusRecord(BaseModel):
    corpus_id: str
    name: str
    source_type: SourceType
    visibility: CorpusVisibility
    allowed_roles: list[str] = Field(default_factory=list)
    document_count: int = 0


class ListCorporaOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    corpora: list[CorpusRecord] = Field(default_factory=list)
    total: int = 0
    summary: str


class KnowledgeFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    year_min: int | None = None
    year_max: int | None = None
    author: str | None = None
    identifier: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)


class SearchKnowledgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=500)
    corpus_ids: list[str] | None = None
    source_types: list[SourceType] | None = None
    filters: KnowledgeFilters | None = None
    top_k: int = Field(default=8, ge=1, le=50)


class EvidenceCard(BaseModel):
    """A cited passage that can be traced back to its original location."""

    passage_id: str
    corpus_id: str
    source_type: SourceType
    title: str
    authors_or_assignee: str | None = None
    year: int | None = None
    identifier: str | None = None
    locator: PassageLocator = Field(default_factory=PassageLocator)
    excerpt: str
    score: float
    url: str | None = None


class SearchKnowledgeOutput(BaseModel):
    """Search result; "no results" is a successful empty list, not an error."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    query: str
    passages: list[EvidenceCard] = Field(default_factory=list)
    total: int = 0
    fallback: str | None = None
    low_confidence: bool = False
    summary: str


class FetchPassageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passage_id: str = Field(min_length=1, max_length=100)


class PassageDetail(BaseModel):
    passage_id: str
    document_id: str
    corpus_id: str
    source_type: SourceType
    title: str
    authors_or_assignee: str | None = None
    year: int | None = None
    identifier: str | None = None
    locator: PassageLocator = Field(default_factory=PassageLocator)
    content: str
    excerpt: str
    url: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class FetchPassageOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    passage: PassageDetail
    summary: str


__all__ = [
    "CorpusRecord",
    "CorpusVisibility",
    "EvidenceCard",
    "FetchPassageInput",
    "FetchPassageOutput",
    "KnowledgeFilters",
    "ListCorporaOutput",
    "PassageDetail",
    "PassageLocator",
    "SearchKnowledgeInput",
    "SearchKnowledgeOutput",
    "SourceType",
]

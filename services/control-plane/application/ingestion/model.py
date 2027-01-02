from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePath
from typing import Any
from uuid import UUID

SUPPORTED_DOCUMENT_SUFFIXES = (
    ".pdf",
    ".docx",
    ".xlsx",
    ".xlsm",
    ".md",
    ".markdown",
    ".html",
    ".htm",
)
SUPPORTED_FORMAT_LABEL = "PDF、Word（.docx）、Excel（.xlsx/.xlsm）、Markdown、HTML"
CORPUS_VISIBILITIES = ("tenant", "restricted")
WORKBENCH_ROLES = ("member", "viewer")
DEFAULT_MAX_DOCUMENT_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
DEFAULT_MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_FILES = 500
DEFAULT_MAX_ARCHIVE_FILE_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_COMPRESSION_RATIO = 100
DOCUMENT_STATUSES = ("pending", "parsed", "indexed", "failed", "archived")


class DocumentIngestionError(Exception):
    """Base error for the admin enterprise-document ingestion module."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidEnterpriseDocument(DocumentIngestionError):
    """The upload or corpus selection violates the ingestion rules (HTTP 400)."""


class TenantNotFound(DocumentIngestionError):
    """The tenant does not exist or is not active (HTTP 404)."""


class CorpusNotFound(DocumentIngestionError):
    """The selected corpus does not exist in the tenant (HTTP 404)."""


class DocumentNotFound(DocumentIngestionError):
    """The selected document does not exist in the tenant (HTTP 404)."""


class DocumentStateConflict(DocumentIngestionError):
    """The document is not in a state that allows the requested action (HTTP 409)."""


class KnowledgeIngestionUnavailable(DocumentIngestionError):
    """The knowledge service could not be reached or failed (HTTP 503)."""


@dataclass(frozen=True)
class CorpusSummary:
    corpus_id: UUID
    name: str
    source_type: str
    visibility: str
    allowed_roles: tuple[str, ...]
    document_count: int


@dataclass(frozen=True)
class DocumentSummary:
    document_id: UUID
    corpus_id: UUID
    title: str
    filename: str
    status: str
    error: str | None
    version: int
    created_at: datetime | None
    updated_at: datetime | None
    archive_path: str | None = None
    archive_filename: str | None = None


@dataclass(frozen=True)
class RegisteredDocument:
    document_id: UUID
    title: str
    filename: str
    status: str
    reason: str | None
    version: int


@dataclass(frozen=True)
class ArchiveSkip:
    """An archive member that was not ingested, with the reason shown to the administrator."""

    path: str
    filename: str
    reason: str


@dataclass(frozen=True)
class ArchiveSummary:
    """The archive an ingestion expanded, as reported back to the admin portal."""

    filename: str
    kind: str


@dataclass(frozen=True)
class IngestionReceipt:
    corpus: CorpusSummary
    documents: tuple[RegisteredDocument, ...]
    skipped: tuple[ArchiveSkip, ...] = ()
    archive: ArchiveSummary | None = None


@dataclass(frozen=True)
class DocumentUpload:
    filename: str
    content: bytes
    title: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CorpusSelection:
    """Existing corpus (by id) or a new internal-report corpus (by name + access rules)."""

    corpus_id: UUID | None = None
    name: str | None = None
    visibility: str = "tenant"
    allowed_roles: tuple[str, ...] = ()

    @property
    def is_new(self) -> bool:
        return self.corpus_id is None

    def validate(self) -> None:
        if self.corpus_id is not None:
            if self.name:
                raise InvalidEnterpriseDocument("不能同时指定已有语料库与新建语料库名称")
            return
        if not (self.name or "").strip():
            raise InvalidEnterpriseDocument("需要选择已有语料库或填写新建语料库名称")
        if self.visibility not in CORPUS_VISIBILITIES:
            raise InvalidEnterpriseDocument("语料库可见性无效")
        invalid = [role for role in self.allowed_roles if role not in WORKBENCH_ROLES]
        if invalid:
            raise InvalidEnterpriseDocument(f"允许角色无效：{'、'.join(invalid)}")
        if self.visibility == "restricted" and not self.allowed_roles:
            raise InvalidEnterpriseDocument("受限语料库需要至少一个允许角色")

    def normalized(self) -> CorpusSelection:
        return CorpusSelection(
            corpus_id=self.corpus_id,
            name=(self.name or "").strip() or None,
            visibility=self.visibility,
            allowed_roles=tuple(self.allowed_roles),
        )


class DocumentFormatPolicy:
    """Enforces the supported single-document formats and the per-file size limit."""

    def __init__(
        self,
        supported_suffixes: tuple[str, ...] = SUPPORTED_DOCUMENT_SUFFIXES,
        max_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES,
    ) -> None:
        self._supported = supported_suffixes
        self._max_bytes = max_bytes

    def validate(self, upload: DocumentUpload) -> None:
        self.validate_filename(upload.filename)
        if not upload.content:
            raise InvalidEnterpriseDocument("文件内容为空")
        self.validate_size(len(upload.content))

    def validate_filename(self, filename: str) -> None:
        clean = filename.strip()
        if not clean:
            raise InvalidEnterpriseDocument("文件名不能为空")
        suffix = PurePath(clean).suffix.lower()
        if suffix not in self._supported:
            label = suffix or "无扩展名"
            raise InvalidEnterpriseDocument(
                f"不支持的文件格式：{label}（支持 {SUPPORTED_FORMAT_LABEL}）"
            )

    def validate_size(self, size: int) -> None:
        if size > self._max_bytes:
            limit_mb = self._max_bytes // (1024 * 1024)
            raise InvalidEnterpriseDocument(f"文件大小超过上限 {limit_mb} MB")

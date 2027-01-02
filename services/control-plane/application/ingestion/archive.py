from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Protocol

from application.ingestion.model import (
    DEFAULT_MAX_ARCHIVE_BYTES,
    DEFAULT_MAX_ARCHIVE_FILE_BYTES,
    DEFAULT_MAX_ARCHIVE_FILES,
    DEFAULT_MAX_COMPRESSION_RATIO,
    DEFAULT_MAX_EXTRACTED_BYTES,
    SUPPORTED_DOCUMENT_SUFFIXES,
    SUPPORTED_FORMAT_LABEL,
    ArchiveSkip,
    DocumentUpload,
    InvalidEnterpriseDocument,
)

NESTED_ARCHIVE_SUFFIXES = (
    ".zip",
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
    ".rar",
    ".7z",
)
DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class ArchiveLimits:
    """Size, count and compression-ratio bounds enforced before and during expansion."""

    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES
    max_extracted_bytes: int = DEFAULT_MAX_EXTRACTED_BYTES
    max_file_count: int = DEFAULT_MAX_ARCHIVE_FILES
    max_file_bytes: int = DEFAULT_MAX_ARCHIVE_FILE_BYTES
    max_compression_ratio: int = DEFAULT_MAX_COMPRESSION_RATIO


@dataclass(frozen=True)
class ArchiveEntry:
    """Declared metadata of one archive member, read before its content is decompressed."""

    path: str
    size: int
    compressed_size: int | None = None
    is_directory: bool = False
    is_symlink: bool = False
    is_special: bool = False
    ordinal: int = 0


class ArchiveSource(Protocol):
    """A single opened archive stream; members are read one at a time under policy control."""

    def kind(self) -> str: ...

    def entries(self) -> Iterator[ArchiveEntry]: ...

    def read(self, entry: ArchiveEntry) -> bytes: ...

    def close(self) -> None: ...


class ArchiveReader(Protocol):
    """Opens supported archive formats into an :class:`ArchiveSource`."""

    def kind_of(self, filename: str) -> str | None: ...

    def open(self, filename: str, content: bytes) -> ArchiveSource: ...


@dataclass(frozen=True)
class ArchiveExpansion:
    """The outcome of expanding an archive: documents to ingest plus skipped members."""

    archive_filename: str
    kind: str
    documents: tuple[DocumentUpload, ...] = field(default_factory=tuple)
    skipped: tuple[ArchiveSkip, ...] = field(default_factory=tuple)


class ArchiveExpander:
    """Enforces archive safety limits and expands exactly one level of members."""

    def __init__(
        self,
        reader: ArchiveReader,
        limits: ArchiveLimits | None = None,
        supported_suffixes: tuple[str, ...] = SUPPORTED_DOCUMENT_SUFFIXES,
        nested_suffixes: tuple[str, ...] = NESTED_ARCHIVE_SUFFIXES,
    ) -> None:
        self._reader = reader
        self._limits = limits if limits is not None else ArchiveLimits()
        self._supported = supported_suffixes
        self._nested = nested_suffixes

    def handles(self, filename: str) -> bool:
        return self._reader.kind_of(filename) is not None

    def expand(
        self,
        upload: DocumentUpload,
        title_overrides: Mapping[str, str] | None = None,
    ) -> ArchiveExpansion:
        self._validate_archive_size(upload.content)
        source = self._reader.open(upload.filename, upload.content)
        try:
            return self._expand_source(upload, source, title_overrides or {})
        finally:
            source.close()

    def _expand_source(
        self,
        upload: DocumentUpload,
        source: ArchiveSource,
        title_overrides: Mapping[str, str],
    ) -> ArchiveExpansion:
        archive_size = len(upload.content)
        pending: list[tuple[str, str, bytes]] = []
        skipped: list[ArchiveSkip] = []
        file_count = 0
        declared_total = 0
        actual_total = 0
        for entry in source.entries():
            path = self._safe_path(entry)
            if entry.is_directory:
                continue
            file_count += 1
            self._check_file_count(file_count)
            self._check_member_size(entry, path)
            declared_total += entry.size
            self._check_extracted_total(declared_total)
            self._check_member_ratio(entry, path)
            self._check_archive_ratio(declared_total, archive_size)
            filename = PurePosixPath(path).name
            skip_reason = self._skip_reason(path, filename)
            if skip_reason is not None:
                skipped.append(ArchiveSkip(path=path, filename=filename, reason=skip_reason))
                continue
            content = self._read(source, entry, path)
            actual_total += len(content)
            self._check_extracted_total(actual_total)
            self._check_archive_ratio(actual_total, archive_size)
            if not content:
                skipped.append(
                    ArchiveSkip(path=path, filename=filename, reason=f"文件内容为空：{path}")
                )
                continue
            pending.append((path, filename, content))
        if file_count == 0:
            raise InvalidEnterpriseDocument("压缩包为空，没有可录入的文件")
        documents = self._documents(upload.filename, pending, title_overrides)
        return ArchiveExpansion(
            archive_filename=upload.filename,
            kind=source.kind(),
            documents=documents,
            skipped=tuple(skipped),
        )

    def _validate_archive_size(self, content: bytes) -> None:
        if not content:
            raise InvalidEnterpriseDocument("压缩包内容为空")
        limit = self._limits.max_archive_bytes
        if len(content) > limit:
            raise InvalidEnterpriseDocument(f"压缩包大小超过上限 {self._size_label(limit)}")

    def _safe_path(self, entry: ArchiveEntry) -> str:
        raw = entry.path
        if entry.is_symlink:
            raise InvalidEnterpriseDocument(f"压缩包包含符号链接成员：{raw}")
        if entry.is_special:
            raise InvalidEnterpriseDocument(f"压缩包包含特殊文件成员：{raw}")
        if "\x00" in raw:
            raise InvalidEnterpriseDocument(f"压缩包包含非法路径成员：{raw}")
        name = raw.replace("\\", "/")
        if name.startswith("/") or DRIVE_PREFIX.match(name):
            raise InvalidEnterpriseDocument(f"压缩包包含绝对路径成员：{raw}")
        components: list[str] = []
        for part in name.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise InvalidEnterpriseDocument(f"压缩包包含路径穿越成员：{raw}")
            components.append(part)
        if not components:
            raise InvalidEnterpriseDocument(f"压缩包包含非法路径成员：{raw}")
        return "/".join(components)

    def _check_file_count(self, count: int) -> None:
        limit = self._limits.max_file_count
        if count > limit:
            raise InvalidEnterpriseDocument(f"压缩包内文件数超过上限 {limit} 份")

    def _check_member_size(self, entry: ArchiveEntry, path: str) -> None:
        limit = self._limits.max_file_bytes
        if entry.size > limit:
            raise InvalidEnterpriseDocument(
                f"压缩包内单个文件大小超过上限 {self._size_label(limit)}：{path}"
            )

    def _check_extracted_total(self, total: int) -> None:
        limit = self._limits.max_extracted_bytes
        if total > limit:
            raise InvalidEnterpriseDocument(
                f"压缩包解压总量超过上限 {self._size_label(limit)}"
            )

    def _check_member_ratio(self, entry: ArchiveEntry, path: str) -> None:
        if entry.size <= 0 or entry.compressed_size is None:
            return
        ratio = self._limits.max_compression_ratio
        compressed = entry.compressed_size
        if compressed <= 0 or entry.size > compressed * ratio:
            raise InvalidEnterpriseDocument(f"压缩包成员压缩比超过上限 {ratio}:1：{path}")

    def _check_archive_ratio(self, extracted: int, archive_size: int) -> None:
        if extracted <= 0:
            return
        ratio = self._limits.max_compression_ratio
        if extracted > archive_size * ratio:
            raise InvalidEnterpriseDocument(f"压缩包整包压缩比超过上限 {ratio}:1")

    def _skip_reason(self, path: str, filename: str) -> str | None:
        lowered = path.lower()
        if lowered.endswith(self._nested):
            return f"嵌套压缩包不递归解析：{path}"
        suffix = PurePosixPath(filename).suffix.lower()
        if suffix not in self._supported:
            return (
                f"不支持的文件格式：{suffix or '无扩展名'}"
                f"（支持 {SUPPORTED_FORMAT_LABEL}）"
            )
        return None

    def _read(self, source: ArchiveSource, entry: ArchiveEntry, path: str) -> bytes:
        try:
            data = source.read(entry)
        except InvalidEnterpriseDocument:
            raise
        except Exception as error:
            raise InvalidEnterpriseDocument(f"压缩包内容损坏：{path}") from error
        if len(data) > entry.size:
            raise InvalidEnterpriseDocument(f"压缩包内容与声明大小不符：{path}")
        return data

    def _documents(
        self,
        archive_filename: str,
        pending: list[tuple[str, str, bytes]],
        title_overrides: Mapping[str, str],
    ) -> tuple[DocumentUpload, ...]:
        stem_counts: dict[str, int] = {}
        for _, filename, _ in pending:
            stem = PurePosixPath(filename).stem
            stem_counts[stem] = stem_counts.get(stem, 0) + 1
        documents: list[DocumentUpload] = []
        for path, filename, content in pending:
            title = self._title_for(path, filename, stem_counts, title_overrides)
            documents.append(
                DocumentUpload(
                    filename=filename,
                    content=content,
                    title=title,
                    metadata={
                        "archive_filename": archive_filename,
                        "archive_path": path,
                    },
                )
            )
        return tuple(documents)

    def _title_for(
        self,
        path: str,
        filename: str,
        stem_counts: dict[str, int],
        title_overrides: Mapping[str, str],
    ) -> str:
        override = title_overrides.get(path)
        if override is None:
            override = title_overrides.get(filename)
        if override is not None and override.strip():
            return override.strip()
        stem = PurePosixPath(filename).stem
        if stem_counts.get(stem, 0) > 1:
            suffix = PurePosixPath(path).suffix
            return path[: len(path) - len(suffix)] if suffix else path
        return stem

    def _size_label(self, limit: int) -> str:
        for unit, suffix in ((1024**3, "GB"), (1024**2, "MB"), (1024, "KB")):
            if limit >= unit and limit % unit == 0:
                return f"{limit // unit} {suffix}"
        return f"{limit} 字节"

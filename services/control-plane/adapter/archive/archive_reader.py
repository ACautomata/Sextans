from __future__ import annotations

import io
import stat
import tarfile
import zipfile
from collections.abc import Iterator

from application.ingestion.archive import ArchiveEntry, ArchiveSource
from application.ingestion.model import InvalidEnterpriseDocument


class ZipArchiveSource:
    """Reads one opened zip archive member by member under the expander's control."""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self._archive = archive
        self._infos = archive.infolist()

    def kind(self) -> str:
        return "zip"

    def entries(self) -> Iterator[ArchiveEntry]:
        for ordinal, info in enumerate(self._infos):
            mode = (info.external_attr >> 16) & 0o170000
            yield ArchiveEntry(
                path=info.filename,
                size=int(info.file_size),
                compressed_size=int(info.compress_size),
                is_directory=info.is_dir(),
                is_symlink=stat.S_ISLNK(mode),
                is_special=stat.S_ISCHR(mode)
                or stat.S_ISBLK(mode)
                or stat.S_ISFIFO(mode)
                or stat.S_ISSOCK(mode),
                ordinal=ordinal,
            )

    def read(self, entry: ArchiveEntry) -> bytes:
        info = self._infos[entry.ordinal]
        if info.flag_bits & 0x1:
            raise InvalidEnterpriseDocument(f"压缩包包含加密文件：{entry.path}")
        with self._archive.open(info) as stream:
            return stream.read(entry.size + 1)

    def close(self) -> None:
        self._archive.close()


class TarArchiveSource:
    """Streams a gzip-compressed tar archive member by member without seeking back."""

    def __init__(self, archive: tarfile.TarFile) -> None:
        self._archive = archive
        self._current: tarfile.TarInfo | None = None
        self._current_ordinal = -1

    def kind(self) -> str:
        return "tar.gz"

    def entries(self) -> Iterator[ArchiveEntry]:
        try:
            for ordinal, member in enumerate(self._archive):
                self._current = member
                self._current_ordinal = ordinal
                yield ArchiveEntry(
                    path=member.name,
                    size=int(member.size),
                    compressed_size=None,
                    is_directory=member.isdir(),
                    is_symlink=member.issym() or member.islnk(),
                    is_special=member.ischr() or member.isblk() or member.isfifo(),
                    ordinal=ordinal,
                )
        except (tarfile.TarError, OSError, EOFError) as error:
            raise InvalidEnterpriseDocument("无法读取压缩包：压缩包内容损坏") from error

    def read(self, entry: ArchiveEntry) -> bytes:
        if self._current is None or entry.ordinal != self._current_ordinal:
            raise InvalidEnterpriseDocument("无法读取压缩包：成员顺序异常")
        stream = self._archive.extractfile(self._current)
        if stream is None:
            return b""
        return stream.read(entry.size + 1)

    def close(self) -> None:
        self._archive.close()


class StandardArchiveReader:
    """Opens `.zip`, `.tar.gz` and `.tgz` archives from memory."""

    ZIP_SUFFIXES = (".zip",)
    TAR_GZ_SUFFIXES = (".tar.gz", ".tgz")

    def kind_of(self, filename: str) -> str | None:
        lowered = filename.strip().lower()
        if lowered.endswith(self.ZIP_SUFFIXES):
            return "zip"
        if lowered.endswith(self.TAR_GZ_SUFFIXES):
            return "tar.gz"
        return None

    def open(self, filename: str, content: bytes) -> ArchiveSource:
        kind = self.kind_of(filename)
        if kind == "zip":
            return self._open_zip(filename, content)
        if kind == "tar.gz":
            return self._open_tar_gz(filename, content)
        raise InvalidEnterpriseDocument(f"不支持的压缩包格式：{filename}")

    def _open_zip(self, filename: str, content: bytes) -> ArchiveSource:
        try:
            archive = zipfile.ZipFile(io.BytesIO(content))
        except (zipfile.BadZipFile, OSError, ValueError) as error:
            raise InvalidEnterpriseDocument(f"无法读取压缩包：{filename}") from error
        return ZipArchiveSource(archive)

    def _open_tar_gz(self, filename: str, content: bytes) -> ArchiveSource:
        try:
            archive = tarfile.TarFile.gzopen(
                name=None, mode="r", fileobj=io.BytesIO(content)
            )
        except (tarfile.TarError, OSError, EOFError) as error:
            raise InvalidEnterpriseDocument(f"无法读取压缩包：{filename}") from error
        return TarArchiveSource(archive)

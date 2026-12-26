from __future__ import annotations

from datetime import datetime
from typing import Protocol

from runtime_app.archive.model import ArchiveAppendResult, ArchiveDraft


class ArchiveRecorder(Protocol):
    """Infrastructure port owned by runtime, outside all ReAct decisions."""

    async def append(self, draft: ArchiveDraft) -> ArchiveAppendResult: ...


class ArchiveWriteConnection(Protocol):
    async def execute(self, sql: str, parameters: tuple | None = None) -> object: ...


class PostgresArchiveGateway(Protocol):
    async def append(
        self, draft: ArchiveDraft, object_key: str, now: datetime
    ) -> ArchiveAppendResult: ...


class RawObjectStore(Protocol):
    async def put(self, key: str, data: bytes, content_type: str) -> None: ...
    async def get(self, key: str) -> bytes: ...
    async def list_keys(self, prefix: str) -> list[str]: ...
    async def promote(self, staging_key: str, final_key: str) -> None: ...
    async def discard_staging(self, key: str) -> bool: ...

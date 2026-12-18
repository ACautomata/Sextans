from __future__ import annotations

from typing import Protocol


class ObjectStore(Protocol):
    """Binary object storage for original documents and parsed artifacts (MinIO corpus bucket)."""

    async def put(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def exists(self, key: str) -> bool: ...

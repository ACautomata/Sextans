from __future__ import annotations

from typing import Protocol


class ArtifactObjectStore(Protocol):
    """Object storage for exported artifact files (MinIO artifacts bucket)."""

    def put(self, key: str, data: bytes, content_type: str) -> None: ...

    def get(self, key: str) -> bytes: ...

    def exists(self, key: str) -> bool: ...

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class StagedRawObject:
    key: str
    sha256: str
    byte_length: int
    content_type: str = "application/json"


class RawObjectStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str) -> None: ...
    def get(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def list_keys(self, prefix: str) -> list[str]: ...
    def promote(self, staging_key: str, final_key: str) -> None: ...
    def discard_staging(self, key: str) -> bool: ...

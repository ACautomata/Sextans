from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StoredObject:
    data: bytes
    content_type: str


class InMemoryObjectStore:
    """In-memory object store used by tests and local scripts (no network)."""

    def __init__(self) -> None:
        self._objects: dict[str, StoredObject] = {}

    async def put(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        self._objects[key] = StoredObject(data=data, content_type=content_type)

    async def get(self, key: str) -> bytes:
        if key not in self._objects:
            raise KeyError(key)
        return self._objects[key].data

    async def exists(self, key: str) -> bool:
        return key in self._objects

    def keys(self) -> list[str]:
        return list(self._objects)

    def __iter__(self):
        return iter(self._objects)

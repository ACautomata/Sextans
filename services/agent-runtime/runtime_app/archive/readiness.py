from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Protocol
from uuid import uuid4

from runtime_app.archive.capacity import ArchiveCapacityPolicy


class ReadinessObjects(Protocol):
    def put_sync(self, key: str, data: bytes) -> None: ...
    def get_sync(self, key: str) -> bytes: ...
    def remove_sync(self, key: str) -> None: ...
    def used_bytes(self) -> int: ...


class ArchiveReadinessProbe:
    """Verify an isolated probe object; never alter a raw or staging trajectory key."""

    def __init__(self, objects: ReadinessObjects, capacity: ArchiveCapacityPolicy) -> None:
        self._objects = objects
        self._capacity = capacity

    async def ready(self) -> bool:
        key = f"operations/readiness/{uuid4()}.probe"
        payload = b"sextans-runtime-archive-readiness"
        try:
            self._capacity.before_write(await asyncio.to_thread(self._objects.used_bytes))
            await asyncio.to_thread(self._objects.put_sync, key, payload)
            return await asyncio.to_thread(self._objects.get_sync, key) == payload
        except Exception:
            return False
        finally:
            with suppress(Exception):
                await asyncio.to_thread(self._objects.remove_sync, key)

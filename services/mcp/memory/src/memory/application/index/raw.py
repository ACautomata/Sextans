from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from memory.application.hot_note.model import ActorIdentity, HotNoteNotFound
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexForbidden, MemoryIndexNotFound


@dataclass(frozen=True)
class RawRecordRead:
    record_id: UUID
    sequence: int
    sha256: str
    content: str
    content_json: Any
    integrity_verified: bool
    provenance: str = "raw_fact"


class AuthorizedRawReader(Protocol):
    async def read(
        self, identity: ActorIdentity, session_id: UUID, record_id: UUID
    ) -> RawRecordRead: ...


class ReadIndexedRawRecord:
    """Only a current, authorized index reference can dereference a raw object."""

    def __init__(
        self, indexes, raw: AuthorizedRawReader, access, authorization: MemoryAuthorization
    ) -> None:
        self._indexes = indexes
        self._raw = raw
        self._access = access
        self._authorization = authorization

    async def read(
        self, identity: ActorIdentity, session_id: UUID, index_id: UUID, record_id: UUID
    ) -> RawRecordRead:
        task = await self._access.authorize(identity, session_id, write=False)
        if task is None:
            raise HotNoteNotFound(str(session_id))
        self._authorization.read_scope(identity, task)
        task.authorize(identity, write=False)
        index = await self._indexes.get(identity.tenant_id, session_id, index_id)
        if index is None:
            raise MemoryIndexNotFound(str(index_id))
        reference = next((ref for ref in index.record_refs if ref.record_id == record_id), None)
        if reference is None or index.actor_id != identity.actor_id and identity.role != "admin":
            raise MemoryIndexForbidden("raw reference is not in this actor's index")
        record = await self._raw.read(identity, session_id, record_id)
        if record.sequence != reference.sequence or record.sha256 != reference.sha256:
            raise MemoryIndexForbidden("raw reference integrity or task order changed")
        if hashlib.sha256(record.content.encode("utf-8")).hexdigest() != record.sha256:
            raise MemoryIndexForbidden("raw content hash does not match")
        return record

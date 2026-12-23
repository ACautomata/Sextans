from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans_contracts.memory import MemoryIndexQueryInput, MemoryIndexQueryOutput

from memory.application.hot_note.model import ActorIdentity, HotNoteNotFound
from memory.application.hot_note.repository import TaskAccessRepository
from memory.application.index.access import MemoryAuthorization


class ScopedIndexQuery(Protocol):
    async def execute(
        self,
        identity: ActorIdentity,
        session_id: UUID,
        sql: str,
        *,
        row_limit: int,
        byte_limit: int,
        timeout_ms: int,
    ) -> MemoryIndexQueryOutput: ...


class QueryMemoryIndex:
    def __init__(
        self,
        query: ScopedIndexQuery,
        access: TaskAccessRepository,
        authorization: MemoryAuthorization,
    ) -> None:
        self._query = query
        self._access = access
        self._authorization = authorization

    async def execute(
        self, identity: ActorIdentity, request: MemoryIndexQueryInput
    ) -> MemoryIndexQueryOutput:
        task = await self._access.authorize(identity, request.session_id, write=False)
        if task is None:
            raise HotNoteNotFound(str(request.session_id))
        scope = self._authorization.read_scope(identity, task)
        task.authorize(identity, write=False)
        return await self._query.execute(
            scope,
            request.session_id,
            request.sql,
            row_limit=request.row_limit,
            byte_limit=request.byte_limit,
            timeout_ms=request.timeout_ms,
        )

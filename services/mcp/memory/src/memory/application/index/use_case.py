from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sextans_contracts.memory import (
    MemoryIndexCreateInput,
    MemoryIndexOutput,
    MemoryIndexReviseInput,
)

from memory.application.hotnote.model import ActorIdentity, HotNoteNotFound
from memory.application.hotnote.repository import TaskAccessRepository
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import (
    MemoryIndexAggregate,
    MemoryIndexConflict,
    MemoryIndexDraft,
    MemoryIndexForbidden,
    MemoryIndexNotFound,
)
from memory.application.index.repository import MemoryIndexRepository, RawReferenceRepository


class MemoryIndexUseCase:
    def __init__(
        self,
        repository: MemoryIndexRepository,
        access: TaskAccessRepository,
        records: RawReferenceRepository,
        authorization: MemoryAuthorization | None = None,
    ) -> None:
        self._repository = repository
        self._access = access
        self._records = records
        self._authorization = authorization or MemoryAuthorization()

    async def create(
        self, identity: ActorIdentity, request: MemoryIndexCreateInput
    ) -> MemoryIndexOutput:
        if request.index_id is not None:
            return await self._revise(identity, request)
        task = await self._authorize(identity, request.session_id)
        return await self._append(identity, request, None, task=task)

    async def revise(
        self, identity: ActorIdentity, request: MemoryIndexReviseInput
    ) -> MemoryIndexOutput:
        task = await self._authorize(identity, request.session_id)
        current = await self._repository.get(
            identity.tenant_id, request.session_id, request.index_id
        )
        if current is None:
            raise MemoryIndexNotFound(str(request.index_id))
        if current.actor_id != identity.actor_id and identity.role != "admin":
            raise MemoryIndexForbidden("only the original actor or an admin can revise an index")
        if current.version != request.expected_version:
            raise MemoryIndexConflict("index version changed")
        return await self._append(identity, request, current, task=task)

    async def _authorize(self, identity: ActorIdentity, session_id: UUID):
        task = await self._access.authorize(identity, session_id, write=True)
        if task is None:
            raise HotNoteNotFound(str(session_id))
        self._authorization.require(identity, task, write=True)
        task.authorize(identity, write=True)
        if not task.writable:
            raise MemoryIndexForbidden("research task is read-only")
        return task

    async def _append(
        self, identity: ActorIdentity, request, current, *, task
    ) -> MemoryIndexOutput:
        existing = await self._repository.by_idempotency_key(
            identity.tenant_id, request.session_id, request.idempotency_key
        )
        if (
            existing is not None
            and existing.actor_id != identity.actor_id
            and identity.role != "admin"
        ):
            raise MemoryIndexForbidden("idempotency key belongs to another actor")
        refs = await self._references(identity, request, task=task)
        draft = MemoryIndexDraft.create(request.reason, request.summary, request.tags, refs)
        if existing is not None:
            return MemoryIndexOutput(
                index=MemoryIndexAggregate.idempotent(existing, draft), events=[]
            )
        revision, event = MemoryIndexAggregate(current).append(
            identity=identity,
            session_id=request.session_id,
            index_id=request.index_id,
            idempotency_key=request.idempotency_key,
            draft=draft,
            now=datetime.now(UTC),
        )
        stored = await self._repository.append(
            revision, event, owner_id=task.owner_id, actor_role=identity.role
        )
        if stored is None:
            raise MemoryIndexConflict("concurrent index revision")
        return MemoryIndexOutput(
            index=stored,
            events=[event] if stored.index_id == revision.index_id else [],
        )

    async def _references(self, identity, request, *, task):
        refs = []
        for record_id in dict.fromkeys(request.record_refs):
            raw = await self._records.load(record_id)
            if raw is None:
                raise MemoryIndexNotFound(str(record_id))
            raw.authorize(
                self._authorization,
                identity,
                tenant_id=task.tenant_id,
                session_id=request.session_id,
                owner_id=task.owner_id,
                write=True,
            )
            refs.append(raw.reference())
        return tuple(refs)

    async def _revise(self, identity, request):
        raise MemoryIndexConflict("use memory_index_revise for an existing index")

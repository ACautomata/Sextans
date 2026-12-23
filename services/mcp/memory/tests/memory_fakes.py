from __future__ import annotations

from uuid import UUID, uuid4


class InMemoryTaskAccess:
    def __init__(self, tenant_id: UUID, session_id: UUID, owner_id: UUID) -> None:
        self._values = (tenant_id, session_id, owner_id)

    async def authorize(self, identity, session_id: UUID, write: bool):
        from memory.application.hot_note.model import TaskAccess

        tenant_id, expected_session, owner_id = self._values
        if identity.tenant_id != tenant_id or session_id != expected_session:
            return None
        return TaskAccess(
            tenant_id=tenant_id,
            session_id=session_id,
            owner_id=owner_id,
            can_read=identity.user_id == owner_id or identity.role in ("admin", "viewer"),
            can_write=identity.user_id == owner_id and identity.role in ("admin", "member"),
            writable=True,
        )


class InMemoryHotNoteRepository:
    def __init__(self) -> None:
        self.revisions = {}

    async def current(self, tenant_id: UUID, session_id: UUID):
        versions = [
            row
            for row in self.revisions.values()
            if row.session_id == session_id and row.tenant_id == tenant_id
        ]
        return max(versions, key=lambda row: row.version, default=None)

    async def history(self, tenant_id: UUID, session_id: UUID, limit: int = 50):
        return sorted(
            [
                row
                for row in self.revisions.values()
                if row.session_id == session_id and row.tenant_id == tenant_id
            ],
            key=lambda row: row.version,
            reverse=True,
        )

    async def append(self, revision, event):
        key = (revision.tenant_id, revision.session_id)
        current = await self.current(*key)
        actual = current.version if current else 0
        if actual != revision.version - 1:
            return None
        self.revisions[revision.revision_id] = revision
        return revision

    async def ping(self) -> bool:
        return True


class InMemoryRawReferences:
    def __init__(self, tenant_id: UUID, session_id: UUID, owner_id: UUID) -> None:
        self._scope = (tenant_id, session_id, owner_id)
        self.rows = {}

    def add(self, *, kind: str, payload: dict, complete: bool = True):
        import hashlib
        import json

        from memory.application.index.model import RawRecordReference

        tenant_id, session_id, owner_id = self._scope
        record_id = uuid4()
        record = RawRecordReference(
            id=record_id,
            tenant_id=tenant_id,
            session_id=session_id,
            user_id=owner_id,
            actor_id="main",
            kind=kind,
            sequence=len(self.rows) + 1,
            sha256=hashlib.sha256(json.dumps(payload).encode()).hexdigest(),
            role="member",
            complete=complete,
            actor_kind="main_assistant",
        )
        self.rows[record_id] = record
        return record

    def mark_incomplete(self, record_id: UUID) -> None:
        from dataclasses import replace

        self.rows[record_id] = replace(self.rows[record_id], complete=False)

    async def load(self, record_id: UUID):
        return self.rows.get(record_id)


class InMemoryIndexRepository:
    def __init__(self) -> None:
        self.rows = {}
        self.events = []

    async def get(self, tenant_id: UUID, session_id: UUID, index_id: UUID):
        versions = [
            row
            for row in self.rows.values()
            if row.index_id == index_id
            and row.tenant_id == tenant_id
            and row.session_id == session_id
        ]
        return max(versions, key=lambda row: row.version, default=None)

    async def by_idempotency_key(self, tenant_id: UUID, session_id: UUID, key: str):
        return next(
            (
                row
                for row in self.rows.values()
                if row.tenant_id == tenant_id
                and row.session_id == session_id
                and row.idempotency_key == key
            ),
            None,
        )

    async def append(self, revision, event, *, owner_id, actor_role):
        self.rows[(revision.index_id, revision.version)] = revision
        self.events.append(event)
        return revision

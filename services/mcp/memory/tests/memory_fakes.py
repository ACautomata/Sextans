from __future__ import annotations

from uuid import UUID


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

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans_contracts.memory import DeclarativeMemoryEvent, HotNoteRevision

from memory.application.hot_note.model import ActorIdentity, TaskAccess


class PostgresHotNoteRepository:
    """Owns the mcp_memory schema and atomically appends projection + event."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, conninfo: str) -> PostgresHotNoteRepository:
        pool = AsyncConnectionPool(conninfo=conninfo, open=False, kwargs={"row_factory": dict_row})
        await pool.open()
        return cls(pool)

    @property
    def pool(self):
        return self._pool

    async def close(self) -> None:
        await self._pool.close()

    async def ping(self) -> bool:
        async with self._pool.connection() as conn:
            await conn.execute("SELECT 1")
        return True

    async def current(self, tenant_id: UUID, session_id: UUID) -> HotNoteRevision | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM mcp_memory.hot_note_current WHERE tenant_id=%s AND session_id=%s",
                (tenant_id, session_id),
            )
            row = await cursor.fetchone()
        return self._revision(row) if row else None

    async def history(
        self, tenant_id: UUID, session_id: UUID, limit: int = 50
    ) -> list[HotNoteRevision]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM mcp_memory.hot_note_revision "
                "WHERE tenant_id=%s AND session_id=%s ORDER BY version DESC LIMIT %s",
                (tenant_id, session_id, limit),
            )
            rows = await cursor.fetchall()
        return [self._revision(row) for row in rows]

    async def append(
        self, revision: HotNoteRevision, event: DeclarativeMemoryEvent
    ) -> HotNoteRevision | None:
        async with self._pool.connection() as conn, conn.transaction():
            # A task-scoped advisory lock also serializes the first write, when no
            # current row exists for SELECT ... FOR UPDATE to lock.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (str(revision.tenant_id), str(revision.session_id)),
            )
            cursor = await conn.execute(
                "SELECT version FROM mcp_memory.hot_note_current "
                "WHERE tenant_id=%s AND session_id=%s FOR UPDATE",
                (revision.tenant_id, revision.session_id),
            )
            row = await cursor.fetchone()
            actual = row["version"] if row else 0
            if actual != revision.version - 1:
                return None
            values = self._values(revision)
            await conn.execute(
                """INSERT INTO mcp_memory.hot_note_revision (
                    revision_id, tenant_id, session_id, version, content, content_sha256,
                    previous_sha256, author_id, created_at
                ) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)""",
                values,
            )
            if row:
                await conn.execute(
                    """UPDATE mcp_memory.hot_note_current SET revision_id=%s, version=%s,
                    content=%s::jsonb, content_sha256=%s, previous_sha256=%s,
                    author_id=%s, created_at=%s
                    WHERE tenant_id=%s AND session_id=%s""",
                    (
                        revision.revision_id,
                        revision.version,
                        self._json(revision.content.model_dump(mode="json")),
                        revision.content_sha256,
                        revision.previous_sha256,
                        revision.author_id,
                        revision.created_at,
                        revision.tenant_id,
                        revision.session_id,
                    ),
                )
            else:
                await conn.execute(
                    """INSERT INTO mcp_memory.hot_note_current (
                        revision_id, tenant_id, session_id, version, content, content_sha256,
                        previous_sha256, author_id, created_at
                    ) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)""",
                    values,
                )
            await conn.execute(
                """INSERT INTO mcp_memory.memory_event (
                    event_id, tenant_id, session_id, event_type, version, revision_id,
                    actor_id, data, created_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)""",
                (
                    event.event_id,
                    revision.tenant_id,
                    revision.session_id,
                    event.type,
                    event.version,
                    event.revision_id,
                    event.actor_id,
                    self._json(event.model_dump(mode="json")),
                    event.created_at,
                ),
            )
        return revision

    @staticmethod
    def _values(revision: HotNoteRevision) -> tuple[Any, ...]:
        return (
            revision.revision_id,
            revision.tenant_id,
            revision.session_id,
            revision.version,
            PostgresHotNoteRepository._json(revision.content.model_dump(mode="json")),
            revision.content_sha256,
            revision.previous_sha256,
            revision.author_id,
            revision.created_at,
        )

    @staticmethod
    def _revision(row: dict[str, Any]) -> HotNoteRevision:
        return HotNoteRevision(**row)

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)


class PostgresTaskAccessRepository:
    """Reads only authoritative identity and research-task rows; never trusts token RBAC."""

    def __init__(self, repository) -> None:
        self._repository = repository

    async def authorize(
        self, identity: ActorIdentity, session_id: UUID, *, write: bool
    ) -> TaskAccess | None:
        repository = (
            self._repository
            if isinstance(self._repository, PostgresHotNoteRepository)
            else self._repository.current_repository
        )
        pool = repository._pool
        async with pool.connection() as conn:
            cursor = await conn.execute(
                """SELECT s.tenant_id, s.id AS session_id, s.user_id AS owner_id,
                          s.status, s.kind, u.role, u.is_active
                   FROM session.session s
                   JOIN identity.user u ON u.id = %s AND u.tenant_id = s.tenant_id
                   WHERE s.tenant_id = %s AND s.id = %s""",
                (identity.user_id, identity.tenant_id, session_id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        can_read_all = row["role"] in ("admin", "viewer")
        owner = row["owner_id"] == identity.user_id
        can_read = bool(row["is_active"] and (owner or can_read_all))
        can_write = bool(row["is_active"] and owner and row["role"] in ("admin", "member"))
        return TaskAccess(
            tenant_id=row["tenant_id"],
            session_id=row["session_id"],
            owner_id=row["owner_id"],
            can_read=can_read,
            can_write=can_write,
            writable=row["kind"] == "research_task" and row["status"] == "active",
        )

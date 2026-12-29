from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from psycopg_pool import AsyncConnectionPool
from sextans.contracts.memory import HotNoteContent

from runtime.app.hotnote.model import HotNoteSnapshot


class PostgresHotNoteReader:
    """Read-only outer adapter over mcp_memory.hot_note_current via the archive pool.

    Uses the session connection (search_path=session) and explicitly qualifies
    mcp_memory.hot_note_current, matching the SELECT grant already given to
    agent_runtime by migration 0003 and 02-runtime-least-privilege.sql. It never
    writes the note and never creates a memory index.
    """

    _SELECT_CURRENT = (
        "SELECT version, revision_id, content, content_sha256, author_id, created_at "
        "FROM mcp_memory.hot_note_current "
        "WHERE tenant_id = %s AND session_id = %s LIMIT 1"
    )

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def current(
        self, tenant_id: UUID, session_id: UUID
    ) -> HotNoteSnapshot | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                self._SELECT_CURRENT, (tenant_id, session_id)
            )
            row: tuple[Any, ...] | None = await cursor.fetchone()
        if row is None:
            return None
        version, revision_id, content, content_sha256, author_id, created_at = row
        payload = json.loads(content) if isinstance(content, str) else content
        return HotNoteSnapshot(
            version=int(version),
            revision_id=UUID(str(revision_id)),
            content=HotNoteContent.model_validate(payload),
            content_sha256=str(content_sha256),
            author_id=UUID(str(author_id)) if author_id is not None else None,
            created_at=created_at,
        )

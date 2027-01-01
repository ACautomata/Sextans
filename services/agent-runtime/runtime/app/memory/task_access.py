from __future__ import annotations

from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from runtime.app.memory.authorization import TaskScope


class PostgresTaskAccessReader:
    """Reads authoritative research-task ownership from session.session."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def load(self, *, tenant_id: UUID, session_id: UUID) -> TaskScope | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """
                SELECT id, tenant_id, user_id, status, kind
                FROM session.session
                WHERE id = %s AND tenant_id = %s
                """,
                (session_id, tenant_id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return TaskScope(
            tenant_id=row["tenant_id"],
            session_id=row["id"],
            owner_id=row["user_id"],
            status=row["status"],
            kind=row["kind"],
        )

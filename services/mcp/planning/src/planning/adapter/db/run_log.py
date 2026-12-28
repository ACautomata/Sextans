from __future__ import annotations

from collections.abc import Sequence

from psycopg import sql as pg_sql
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from planning.application.reporting.model import RunLogRecord

TOOL_CALL_SELECT_SQL = """
SELECT tool_call_id, tenant_id, session_id, tool_name, mcp_server, status,
       review_result, input, output, error, created_at
FROM session.tool_call
WHERE tenant_id = %(tenant_id)s::uuid AND tool_call_id = ANY(%(ids)s::text[])
"""


class PostgresRunLogRepository:
    """Reads session.tool_call via SET LOCAL ROLE in a dedicated read-only transaction."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        read_role: str = "mcp_planning_read",
        statement_timeout_ms: int = 3000,
    ) -> None:
        self._pool = pool
        self._read_role = read_role
        self._statement_timeout_ms = statement_timeout_ms

    @classmethod
    async def connect(
        cls,
        conninfo: str,
        read_role: str = "mcp_planning_read",
        statement_timeout_ms: int = 3000,
    ) -> PostgresRunLogRepository:
        pool = AsyncConnectionPool(
            conninfo=conninfo,
            open=False,
            kwargs={"row_factory": dict_row},
            min_size=1,
            max_size=8,
        )
        await pool.open()
        return cls(pool, read_role=read_role, statement_timeout_ms=statement_timeout_ms)

    @property
    def pool(self) -> AsyncConnectionPool:
        return self._pool

    async def close(self) -> None:
        await self._pool.close()

    async def find_by_tool_call_ids(
        self, tenant_id: str, tool_call_ids: Sequence[str]
    ) -> list[RunLogRecord]:
        ids = list(dict.fromkeys(str(item) for item in tool_call_ids))
        if not ids:
            return []
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SET LOCAL TRANSACTION READ ONLY")
            await conn.execute(
                pg_sql.SQL("SET LOCAL ROLE {}").format(pg_sql.Identifier(self._read_role))
            )
            await conn.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (f"{self._statement_timeout_ms}ms",),
            )
            cursor = await conn.execute(
                TOOL_CALL_SELECT_SQL, {"tenant_id": str(tenant_id), "ids": ids}
            )
            raw_rows = await cursor.fetchall()
            names = [column.name for column in cursor.description or []]
            records = [
                row if isinstance(row, dict) else dict(zip(names, row, strict=False))
                for row in raw_rows
            ]
        return [RunLogRecord.from_mapping(record) for record in records]

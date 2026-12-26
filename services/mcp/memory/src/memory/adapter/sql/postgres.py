from __future__ import annotations

import json
from uuid import UUID

from psycopg import sql as pg_sql
from sextans.contracts.memory import MemoryIndexQueryOutput

from memory.adapter.db.postgres import PostgresHotNoteRepository
from memory.adapter.sql.postgres_policy import PostgresSelectPolicy
from memory.application.hotnote.model import ActorIdentity


class SqlResultTooLarge(ValueError):
    pass


class PostgresMemoryQuery:
    """Read-only, local-scoped transaction with explicit server resource limits."""

    def __init__(
        self, hot_notes: PostgresHotNoteRepository, read_role: str = "mcp_memory_read"
    ) -> None:
        self._pool = hot_notes.pool
        self._read_role = read_role

    async def execute(
        self,
        identity: ActorIdentity,
        session_id: UUID,
        sql: str,
        *,
        row_limit: int,
        byte_limit: int,
        timeout_ms: int,
    ) -> MemoryIndexQueryOutput:
        compiled = PostgresSelectPolicy(identity, session_id, row_limit=row_limit).compile(sql)
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                pg_sql.SQL("SET LOCAL ROLE {}").format(pg_sql.Identifier(self._read_role))
            )
            await conn.execute(
                "SELECT set_config('statement_timeout',%s,true)", (f"{timeout_ms}ms",)
            )
            await conn.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")
            for key, value in (
                ("sextans.tenant_id", str(identity.tenant_id)),
                ("sextans.session_id", str(session_id)),
                ("sextans.actor_id", identity.actor_id),
                ("sextans.role", identity.role),
            ):
                await conn.execute("SELECT set_config(%s,%s,true)", (key, value))
            cursor = await conn.execute(compiled.sql, compiled.parameters or None)
            names = [column.name for column in cursor.description or []]
            rows = []
            size = 0
            truncated = False
            for row in await cursor.fetchmany(row_limit + 1):
                encoded = json.dumps(row, ensure_ascii=False, default=str).encode("utf-8")
                if len(rows) >= row_limit or size + len(encoded) > byte_limit:
                    truncated = True
                    break
                rows.append(row)
                size += len(encoded)
        return MemoryIndexQueryOutput(
            columns=names, rows=rows, row_count=len(rows), bytes_returned=size, truncated=truncated
        )

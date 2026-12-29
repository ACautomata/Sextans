from __future__ import annotations

import json
from typing import Protocol
from uuid import UUID

import psycopg
from psycopg import sql as pg_sql
from psycopg_pool import AsyncConnectionPool
from sextans.contracts.memory import ArchiveSqlQueryOutput

from memory.adapter.sql.postgres_policy import PostgresArchiveSelectPolicy
from memory.application.hotnote.model import ActorIdentity
from memory.application.index.model import MemoryIndexForbidden


class SqlPoolHandle(Protocol):
    @property
    def pool(self) -> AsyncConnectionPool: ...


class PostgresArchiveSqlQuery:
    """Read-only, statement-timeout and byte/row bounded SQL on canonical archive."""

    def __init__(
        self, handle: SqlPoolHandle, read_role: str = "mcp_memory_read"
    ) -> None:
        self._pool = handle.pool
        self._read_role = read_role

    async def execute(
        self,
        identity: ActorIdentity,
        session_id: UUID,
        sql: str,
        *,
        owner_id: UUID,
        row_limit: int,
        byte_limit: int,
        timeout_ms: int,
    ) -> ArchiveSqlQueryOutput:
        compiled = PostgresArchiveSelectPolicy(
            identity, session_id, row_limit=row_limit + 1
        ).compile(sql)
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(
                    pg_sql.SQL("SET LOCAL ROLE {}").format(
                        pg_sql.Identifier(self._read_role)
                    )
                )
                await conn.execute("SET LOCAL transaction_read_only = on")
                await conn.execute(
                    "SELECT set_config('statement_timeout',%s,true)",
                    (f"{timeout_ms}ms",),
                )
                await conn.execute(
                    "SET LOCAL idle_in_transaction_session_timeout = '5s'"
                )
                for key, value in (
                    ("sextans.tenant_id", str(identity.tenant_id)),
                    ("sextans.session_id", str(session_id)),
                    ("sextans.user_id", str(owner_id)),
                    ("sextans.actor_id", identity.actor_id),
                    ("sextans.actor_kind", identity.actor_kind),
                    ("sextans.role", identity.role),
                ):
                    await conn.execute("SELECT set_config(%s,%s,true)", (key, value))
                cursor = await conn.execute(compiled.sql, compiled.parameters or None)
                names = [column.name for column in cursor.description or []]
                rows: list[dict] = []
                size = 0
                truncated = False
                for row in await cursor.fetchmany(row_limit + 1):
                    encoded = json.dumps(row, ensure_ascii=False, default=str).encode(
                        "utf-8"
                    )
                    if len(rows) >= row_limit or size + len(encoded) > byte_limit:
                        truncated = True
                        break
                    rows.append(row)
                    size += len(encoded)
        except psycopg.errors.QueryCanceled as exc:
            raise TimeoutError("archive SQL statement timed out") from exc
        except psycopg.errors.InsufficientPrivilege as exc:
            raise MemoryIndexForbidden("archive SQL view access denied") from exc
        except psycopg.errors.ReadOnlySqlTransaction as exc:
            raise MemoryIndexForbidden("archive SQL transaction is read-only") from exc
        return ArchiveSqlQueryOutput(
            session_id=session_id,
            columns=names,
            rows=rows,
            row_count=len(rows),
            bytes_returned=size,
            truncated=truncated,
        )

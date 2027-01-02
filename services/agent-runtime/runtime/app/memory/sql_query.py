from __future__ import annotations

import json

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from runtime.app.memory.authorization import MemoryGrant
from runtime.app.memory.errors import MemoryForbidden, MemorySqlRejected, MemoryTimeout
from runtime.app.memory.repository import SqlQueryResult
from runtime.app.memory.sql_policy import (
    MEMORY_SQL_VIEWS,
    MemorySqlCompiler,
    MemorySqlScope,
)


class PostgresMemorySqlQuery:
    """Read-only, timeout and row/byte bounded SQL over runtime-filtered views."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def execute(
        self,
        grant: MemoryGrant,
        *,
        sql: str,
        row_limit: int,
        byte_limit: int,
        timeout_ms: int,
    ) -> SqlQueryResult:
        scope = MemorySqlScope(
            tenant_id=grant.task.tenant_id,
            session_id=grant.task.session_id,
            owner_id=grant.task.owner_id,
            record_filter=grant.record_filter,
            card_filter=grant.card_filter,
        )
        compiled = MemorySqlCompiler(
            MEMORY_SQL_VIEWS, scope, limit_cap=row_limit + 1
        ).compile(sql)
        try:
            async with (
                self._pool.connection() as conn,
                conn.transaction(),
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                await conn.execute("SET LOCAL transaction_read_only = on")
                await conn.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (f"{timeout_ms}ms",),
                )
                await conn.execute(
                    "SET LOCAL idle_in_transaction_session_timeout = '5s'"
                )
                await cursor.execute(compiled.sql)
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
                    rows.append(json.loads(encoded))
                    size += len(encoded)
        except psycopg.errors.QueryCanceled as exc:
            raise MemoryTimeout(
                "memory_query 执行超时", details={"timeout_ms": timeout_ms}
            ) from exc
        except psycopg.errors.ReadOnlySqlTransaction as exc:
            raise MemorySqlRejected("memory_query 只允许只读查询") from exc
        except psycopg.errors.InsufficientPrivilege as exc:
            raise MemoryForbidden("memory_query 视图访问被拒绝") from exc
        return SqlQueryResult(
            columns=names,
            rows=rows,
            row_count=len(rows),
            bytes_returned=size,
            truncated=truncated,
        )

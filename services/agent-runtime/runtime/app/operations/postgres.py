from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from runtime.app.operations.model import Operation, OperationIdentityConflict


class PostgresOperationStore:
    """Durable operation identity and result, independent of checkpoint replay."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def setup(self) -> None:
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("mcp_operation",))
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS mcp_operation (
                    operation_id TEXT PRIMARY KEY,
                    session_id UUID NOT NULL,
                    tool_call_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    correlation_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output JSONB,
                    error JSONB,
                    run_id TEXT NOT NULL,
                    actor_kind TEXT NOT NULL DEFAULT 'main_assistant',
                    actor_id TEXT NOT NULL DEFAULT 'main',
                    work_id TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute(
                "ALTER TABLE mcp_operation ADD COLUMN IF NOT EXISTS actor_kind "
                "TEXT NOT NULL DEFAULT 'main_assistant'"
            )
            await conn.execute(
                "ALTER TABLE mcp_operation ADD COLUMN IF NOT EXISTS actor_id "
                "TEXT NOT NULL DEFAULT 'main'"
            )
            await conn.execute(
                "ALTER TABLE mcp_operation ADD COLUMN IF NOT EXISTS work_id "
                "TEXT NOT NULL DEFAULT ''"
            )
            await conn.execute("DROP INDEX IF EXISTS mcp_operation_actor_call")
            await conn.execute("DROP INDEX IF EXISTS mcp_operation_actor_idempotency")
            await conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS mcp_operation_actor_call
                ON mcp_operation (session_id, actor_id, work_id, tool_call_id)
            """)
            await conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS mcp_operation_actor_idempotency
                ON mcp_operation (session_id, actor_id, work_id, idempotency_key)
            """)
            await conn.execute("""
                DO $$
                DECLARE constraint_name TEXT;
                BEGIN
                    FOR constraint_name IN
                        SELECT conname FROM pg_constraint
                        WHERE conrelid = 'mcp_operation'::regclass AND contype = 'u'
                          AND pg_get_constraintdef(oid) IN (
                            'UNIQUE (tool_call_id)', 'UNIQUE (idempotency_key)'
                          )
                    LOOP
                        EXECUTE format(
                            'ALTER TABLE mcp_operation DROP CONSTRAINT %I', constraint_name
                        );
                    END LOOP;
                END $$
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS operation_event_receipt (
                    event_id TEXT PRIMARY KEY,
                    operation_id TEXT NOT NULL REFERENCES mcp_operation(operation_id),
                    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS operation_delivery_receipt (
                    receipt_id TEXT PRIMARY KEY,
                    operation_id TEXT NOT NULL UNIQUE REFERENCES mcp_operation(operation_id),
                    claimed_at TIMESTAMPTZ,
                    delivered_at TIMESTAMPTZ
                )
            """)
            for table in ("operation_event_receipt", "operation_delivery_receipt"):
                await conn.execute(f"""
                    DO $$
                    DECLARE constraint_name TEXT;
                    BEGIN
                        FOR constraint_name IN
                            SELECT conname FROM pg_constraint
                            WHERE conrelid = '{table}'::regclass AND contype = 'f'
                              AND confrelid = 'mcp_operation'::regclass
                              AND confupdtype <> 'c'
                        LOOP
                            EXECUTE format(
                                'ALTER TABLE {table} DROP CONSTRAINT %I', constraint_name
                            );
                        END LOOP;
                    END $$
                """)
                await conn.execute(f"""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conrelid = '{table}'::regclass
                              AND conname = '{table}_operation_id_fkey'
                        ) THEN
                            ALTER TABLE {table}
                            ADD CONSTRAINT {table}_operation_id_fkey
                            FOREIGN KEY (operation_id)
                            REFERENCES mcp_operation(operation_id)
                            ON UPDATE CASCADE ON DELETE CASCADE;
                        END IF;
                    END $$
                """)

    @staticmethod
    def _operation(row: dict[str, Any]) -> Operation:
        return Operation(
            operation_id=row["operation_id"],
            session_id=UUID(str(row["session_id"])),
            tool_call_id=row["tool_call_id"],
            tool_name=row["tool_name"],
            correlation_id=row["correlation_id"],
            idempotency_key=row["idempotency_key"],
            status=row["status"],
            output=row["output"],
            error=row["error"],
            run_id=row["run_id"],
            actor_kind=row.get("actor_kind", "main_assistant"),
            actor_id=row.get("actor_id", "main"),
            work_id=row.get("work_id", ""),
        )

    def get_by_tool_call(self, tool_call_id: str) -> Operation | None:
        raise RuntimeError("use get_by_tool_call_async outside synchronous tool code")

    async def get_by_tool_call_async(
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """SELECT * FROM mcp_operation WHERE tool_call_id = %s
                AND (%s::uuid IS NULL OR session_id = %s::uuid)
                AND (%s::text IS NULL OR actor_id = %s)
                AND (%s::text IS NULL OR work_id = %s)""",
                (tool_call_id, session_id, session_id, actor_id, actor_id, work_id, work_id),
            )
            row = await cur.fetchone()
        return self._operation(row) if row else None

    def get(self, operation_id: str) -> Operation | None:
        raise RuntimeError("use get_async outside synchronous completion handling")

    async def get_async(self, operation_id: str) -> Operation | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM mcp_operation WHERE operation_id = %s",
                (operation_id,),
            )
            row = await cur.fetchone()
        return self._operation(row) if row else None

    async def start(self, operation: Operation) -> Operation:
        # Checkpoint replays retain the receipt graph until the authoritative
        # operation identity is known; only reconciliation may replace it.
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """
                    INSERT INTO mcp_operation (
                        operation_id, session_id, tool_call_id, tool_name, correlation_id,
                        idempotency_key, status, output, error, run_id, actor_kind,
                        actor_id, work_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING RETURNING *
                """,
                (
                    operation.operation_id,
                    operation.session_id,
                    operation.tool_call_id,
                    operation.tool_name,
                    operation.correlation_id,
                    operation.idempotency_key,
                    operation.status,
                    psycopg.types.json.Jsonb(operation.output)
                    if operation.output is not None
                    else None,
                    psycopg.types.json.Jsonb(operation.error)
                    if operation.error is not None
                    else None,
                    operation.run_id,
                    operation.actor_kind,
                    operation.actor_id,
                    operation.work_id,
                ),
            )
            row = await cur.fetchone()
            if row is None and operation.terminal:
                # Reconcile only the existing idempotent row. Completing the new
                # operation id first could overwrite a receipt that already won.
                await cur.execute(
                    """UPDATE mcp_operation
                    SET status=%s, output=%s, error=%s, updated_at=now()
                    WHERE status IN ('pending', 'indeterminate')
                      AND (
                        operation_id=%s
                        OR (session_id=%s AND actor_id=%s AND work_id=%s AND tool_call_id=%s)
                        OR (session_id=%s AND actor_id=%s AND work_id=%s AND idempotency_key=%s)
                      )""",
                    (
                        operation.status,
                        psycopg.types.json.Jsonb(operation.output)
                        if operation.output is not None
                        else None,
                        psycopg.types.json.Jsonb(operation.error)
                        if operation.error is not None
                        else None,
                        operation.operation_id,
                        operation.session_id,
                        operation.actor_id,
                        operation.work_id,
                        operation.tool_call_id,
                        operation.session_id,
                        operation.actor_id,
                        operation.work_id,
                        operation.idempotency_key,
                    ),
                )
            if row is None:
                await cur.execute(
                    """SELECT * FROM mcp_operation WHERE operation_id = %s
                    OR (session_id=%s AND actor_id=%s AND work_id=%s AND tool_call_id=%s)
                    OR (session_id=%s AND actor_id=%s AND work_id=%s AND idempotency_key=%s)
                    ORDER BY created_at LIMIT 1""",
                    (
                        operation.operation_id,
                        operation.session_id,
                        operation.actor_id,
                        operation.work_id,
                        operation.tool_call_id,
                        operation.session_id,
                        operation.actor_id,
                        operation.work_id,
                        operation.idempotency_key,
                    ),
                )
                row = await cur.fetchone()
            if row is None:
                raise OperationIdentityConflict(
                    "operation identity is already owned by another session"
                )
        return self._operation(row)

    async def adopt_pending(self, operation: Operation, *, previous_id: str) -> Operation:
        """Adopt the accepted external identity without orphaning durable receipts."""
        if operation.operation_id == previous_id:
            return await self.start(operation)
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """SELECT * FROM mcp_operation WHERE operation_id IN (%s, %s)
                ORDER BY created_at FOR UPDATE""",
                (previous_id, operation.operation_id),
            )
            rows = await cur.fetchall()
            previous = next((row for row in rows if row["operation_id"] == previous_id), None)
            existing = next(
                (row for row in rows if row["operation_id"] == operation.operation_id), None
            )
            if existing is not None:
                return self._operation(existing)
            if previous is None or previous["status"] not in {"pending", "indeterminate"}:
                return await self.start(operation)
            for field in ("session_id", "tool_call_id", "actor_id", "work_id"):
                if previous[field] != getattr(operation, field):
                    raise OperationIdentityConflict("accepted operation identity differs")
            await cur.execute(
                """UPDATE mcp_operation SET operation_id=%s,
                correlation_id=%s, idempotency_key=%s, run_id=%s,
                status=%s, output=NULL, error=NULL, updated_at=now()
                WHERE operation_id=%s RETURNING *""",
                (
                    operation.operation_id,
                    operation.correlation_id,
                    operation.idempotency_key,
                    operation.run_id,
                    operation.status,
                    previous_id,
                ),
            )
            return self._operation(await cur.fetchone())

    async def retire(self, operation_id: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """DELETE FROM mcp_operation
                WHERE operation_id=%s
                  AND (status='indeterminate'
                    OR (tool_name='human_confirmation' AND status='pending'))""",
                (operation_id,),
            )

    async def find_resume(
        self, session_id: str, interrupt_id: str, actor_id: str
    ) -> Operation | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """SELECT * FROM mcp_operation
                WHERE session_id=%s AND tool_name='human_confirmation'
                  AND correlation_id=%s AND output->>'actor_id'=%s
                ORDER BY created_at LIMIT 1""",
                (session_id, interrupt_id, actor_id),
            )
            row = await cur.fetchone()
        return self._operation(row) if row else None

    async def complete(self, operation: Operation, event_id: str) -> bool:
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE mcp_operation
                SET status=%s, output=%s, error=%s, updated_at=now()
                WHERE operation_id=%s AND status IN ('pending', 'indeterminate')
                RETURNING operation_id
                """,
                (
                    operation.status,
                    psycopg.types.json.Jsonb(operation.output)
                    if operation.output is not None
                    else None,
                    psycopg.types.json.Jsonb(operation.error)
                    if operation.error is not None
                    else None,
                    operation.operation_id,
                ),
            )
            if await cur.fetchone() is None:
                return False
            await cur.execute(
                """
                INSERT INTO operation_event_receipt (event_id, operation_id)
                VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING event_id
                """,
                (event_id, operation.operation_id),
            )
            return await cur.fetchone() is not None

    async def terminal_operations(self) -> list[Operation]:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM mcp_operation WHERE status != 'pending' ORDER BY created_at"
            )
            rows = await cur.fetchall()
        return [self._operation(row) for row in rows]

    async def pending_for_session(self, session_id: UUID) -> list[Operation]:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM mcp_operation WHERE session_id=%s ORDER BY created_at",
                (session_id,),
            )
            rows = await cur.fetchall()
        return [self._operation(row) for row in rows]

    async def claim_delivery(self, operation_id: str, receipt_id: str) -> bool:
        """Claim an undelivered completion; expired claims can be recovered."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO operation_delivery_receipt (receipt_id, operation_id, claimed_at)
                VALUES (%s, %s, now())
                ON CONFLICT (operation_id) DO UPDATE SET
                    receipt_id = EXCLUDED.receipt_id, claimed_at = now()
                WHERE operation_delivery_receipt.delivered_at IS NULL
                  AND (
                    operation_delivery_receipt.claimed_at IS NULL
                    OR operation_delivery_receipt.claimed_at < now() - interval '1 minute'
                  )
                RETURNING receipt_id
                """,
                (receipt_id, operation_id),
            )
            return await cur.fetchone() is not None

    async def mark_delivery(self, receipt_id: str, event_id: str) -> None:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE operation_delivery_receipt
                SET delivered_at = now()
                WHERE receipt_id = %s AND delivered_at IS NULL
                """,
                (receipt_id,),
            )

    async def release_delivery(self, receipt_id: str) -> None:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE operation_delivery_receipt SET claimed_at = NULL WHERE receipt_id = %s",
                (receipt_id,),
            )

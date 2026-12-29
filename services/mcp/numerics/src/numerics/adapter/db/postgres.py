from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from numerics.application.solving.model import (
    ERROR_INTERRUPTED,
    ERROR_WORKER_LOST,
    EffectiveResources,
    JobSnapshot,
    NumericalRun,
    RunLease,
    RunOutcome,
    RunStatus,
    StreamCapture,
)

COLUMNS = (
    "id, result_kind, operation_id, tenant_id, session_id, user_id, actor_kind, actor_id, "
    "tool_call_id, code, code_sha256, params, params_sha256, request_hash, requested_resources, "
    "resources, walltime_seconds, run_status, detached, solver_backend, worker_id, lease_id, "
    "lease_expires_at, heartbeat_at, image_digest, environment_lock_hash, exit_code, error_kind, "
    "error_message, result, result_sha256, result_truncated, metrics, stdout, stdout_truncated, "
    "stdout_sha256, stderr, stderr_truncated, stderr_sha256, stdout_ref, stderr_ref, started_at, "
    "finished_at, duration_ms, completion_event_id, completion_delivered_at, delivery_attempts, "
    "next_delivery_at, last_delivery_error, created_at, updated_at"
)

INSERT_SQL = f"""
INSERT INTO mcp_numerics.numerical_run (
    id, result_kind, operation_id, tenant_id, session_id, user_id, actor_kind, actor_id,
    tool_call_id, code, code_sha256, params, params_sha256, request_hash, requested_resources,
    resources, walltime_seconds, run_status, detached, solver_backend, worker_id, lease_id,
    lease_expires_at, heartbeat_at, image_digest, environment_lock_hash, exit_code, error_kind,
    error_message, result, result_sha256, result_truncated, metrics, stdout, stdout_truncated,
    stdout_sha256, stderr, stderr_truncated, stderr_sha256, stdout_ref, stderr_ref, started_at,
    finished_at, duration_ms, completion_event_id, completion_delivered_at, delivery_attempts,
    next_delivery_at, last_delivery_error, created_at, updated_at
) VALUES (
    %(id)s, %(result_kind)s, %(operation_id)s, %(tenant_id)s, %(session_id)s, %(user_id)s,
    %(actor_kind)s, %(actor_id)s, %(tool_call_id)s, %(code)s, %(code_sha256)s, %(params)s,
    %(params_sha256)s, %(request_hash)s, %(requested_resources)s, %(resources)s,
    %(walltime_seconds)s, %(run_status)s, %(detached)s, %(solver_backend)s, %(worker_id)s,
    %(lease_id)s, %(lease_expires_at)s, %(heartbeat_at)s, %(image_digest)s,
    %(environment_lock_hash)s, %(exit_code)s, %(error_kind)s, %(error_message)s, %(result)s,
    %(result_sha256)s, %(result_truncated)s, %(metrics)s, %(stdout)s, %(stdout_truncated)s,
    %(stdout_sha256)s, %(stderr)s, %(stderr_truncated)s, %(stderr_sha256)s, %(stdout_ref)s,
    %(stderr_ref)s, %(started_at)s, %(finished_at)s, %(duration_ms)s,
    %(completion_event_id)s, %(completion_delivered_at)s, %(delivery_attempts)s,
    %(next_delivery_at)s, %(last_delivery_error)s, %(created_at)s, %(updated_at)s
)
ON CONFLICT (tenant_id, operation_id) DO NOTHING
RETURNING {COLUMNS}
"""

UPDATE_SQL = f"""
UPDATE mcp_numerics.numerical_run SET
    run_status = %(run_status)s,
    detached = %(detached)s,
    worker_id = %(worker_id)s,
    lease_id = %(lease_id)s,
    lease_expires_at = %(lease_expires_at)s,
    heartbeat_at = %(heartbeat_at)s,
    image_digest = %(image_digest)s,
    environment_lock_hash = %(environment_lock_hash)s,
    exit_code = %(exit_code)s,
    error_kind = %(error_kind)s,
    error_message = %(error_message)s,
    result = %(result)s,
    result_sha256 = %(result_sha256)s,
    result_truncated = %(result_truncated)s,
    metrics = %(metrics)s,
    stdout = %(stdout)s,
    stdout_truncated = %(stdout_truncated)s,
    stdout_sha256 = %(stdout_sha256)s,
    stderr = %(stderr)s,
    stderr_truncated = %(stderr_truncated)s,
    stderr_sha256 = %(stderr_sha256)s,
    stdout_ref = %(stdout_ref)s,
    stderr_ref = %(stderr_ref)s,
    started_at = %(started_at)s,
    finished_at = %(finished_at)s,
    duration_ms = %(duration_ms)s,
    completion_event_id = %(completion_event_id)s,
    completion_delivered_at = %(completion_delivered_at)s,
    delivery_attempts = %(delivery_attempts)s,
    next_delivery_at = %(next_delivery_at)s,
    last_delivery_error = %(last_delivery_error)s,
    updated_at = now()
WHERE id = %(id)s
RETURNING {COLUMNS}
"""


class PostgresRunRepository:
    """Postgres persistence for numerical_run queue, leases and delivery obligations."""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 0,
        max_size: int = 10,
        connect_timeout_seconds: float = 5.0,
    ) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._connect_timeout_seconds = connect_timeout_seconds
        self._pool: AsyncConnectionPool | None = None

    async def open(self) -> None:
        if self._pool is None:
            pool = AsyncConnectionPool(
                conninfo=self._dsn,
                min_size=self._min_size,
                max_size=self._max_size,
                timeout=self._connect_timeout_seconds,
                open=False,
                kwargs={"row_factory": dict_row, "autocommit": False},
            )
            self._pool = pool
            await pool.open()

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _require_pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            raise RuntimeError("PostgresRunRepository is not opened")
        return self._pool

    async def ping(self) -> bool:
        try:
            pool = self._require_pool()
            async with pool.connection() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    def _from_row(self, row: dict[str, Any]) -> NumericalRun:
        return NumericalRun(
            id=str(row["id"]),
            operation_id=row["operation_id"],
            tenant_id=row["tenant_id"],
            session_id=row["session_id"],
            user_id=row["user_id"],
            actor_kind=row["actor_kind"],
            actor_id=row["actor_id"],
            tool_call_id=row["tool_call_id"],
            code=row["code"],
            code_sha256=row["code_sha256"],
            params=row["params"] or {},
            params_sha256=row["params_sha256"],
            request_hash=row["request_hash"],
            requested_resources=row["requested_resources"] or {},
            resources=EffectiveResources.from_mapping(row["resources"]),
            walltime_seconds=int(row["walltime_seconds"]),
            run_status=RunStatus(row["run_status"]),
            result_kind=row["result_kind"],
            detached=bool(row["detached"]),
            solver_backend=row["solver_backend"],
            lease=RunLease(
                worker_id=row["worker_id"],
                lease_id=row["lease_id"],
                lease_expires_at=row["lease_expires_at"],
                heartbeat_at=row["heartbeat_at"],
            ),
            outcome=RunOutcome(
                exit_code=row["exit_code"],
                error_kind=row["error_kind"],
                error_message=row["error_message"],
                result=row["result"],
                result_sha256=row["result_sha256"],
                result_truncated=bool(row["result_truncated"]),
                metrics=row["metrics"],
                streams=StreamCapture(
                    stdout=row["stdout"] or "",
                    stderr=row["stderr"] or "",
                    stdout_truncated=bool(row["stdout_truncated"]),
                    stderr_truncated=bool(row["stderr_truncated"]),
                    stdout_sha256=row["stdout_sha256"],
                    stderr_sha256=row["stderr_sha256"],
                    stdout_ref=row["stdout_ref"],
                    stderr_ref=row["stderr_ref"],
                ),
            ),
            image_digest=row["image_digest"],
            environment_lock_hash=row["environment_lock_hash"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            duration_ms=row["duration_ms"],
            completion_event_id=(
                str(row["completion_event_id"])
                if row["completion_event_id"] is not None
                else None
            ),
            completion_delivered_at=row["completion_delivered_at"],
            delivery_attempts=int(row["delivery_attempts"] or 0),
            next_delivery_at=row["next_delivery_at"],
            last_delivery_error=row["last_delivery_error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _params(self, run: NumericalRun) -> dict[str, Any]:
        now = run.created_at or datetime.now()
        return {
            "id": UUID(run.id),
            "result_kind": run.result_kind,
            "operation_id": run.operation_id,
            "tenant_id": run.tenant_id,
            "session_id": run.session_id,
            "user_id": run.user_id,
            "actor_kind": run.actor_kind,
            "actor_id": run.actor_id,
            "tool_call_id": run.tool_call_id,
            "code": run.code,
            "code_sha256": run.code_sha256,
            "params": Jsonb(run.params),
            "params_sha256": run.params_sha256,
            "request_hash": run.request_hash,
            "requested_resources": Jsonb(run.requested_resources),
            "resources": Jsonb(run.resources.as_dict()),
            "walltime_seconds": run.walltime_seconds,
            "run_status": run.run_status.value,
            "detached": run.detached,
            "solver_backend": run.solver_backend,
            "worker_id": run.lease.worker_id,
            "lease_id": run.lease.lease_id,
            "lease_expires_at": run.lease.lease_expires_at,
            "heartbeat_at": run.lease.heartbeat_at,
            "image_digest": run.image_digest,
            "environment_lock_hash": run.environment_lock_hash,
            "exit_code": run.outcome.exit_code,
            "error_kind": run.outcome.error_kind,
            "error_message": run.outcome.error_message,
            "result": Jsonb(run.outcome.result) if run.outcome.result is not None else None,
            "result_sha256": run.outcome.result_sha256,
            "result_truncated": run.outcome.result_truncated,
            "metrics": Jsonb(run.outcome.metrics) if run.outcome.metrics is not None else None,
            "stdout": run.outcome.streams.stdout,
            "stdout_truncated": run.outcome.streams.stdout_truncated,
            "stdout_sha256": run.outcome.streams.stdout_sha256,
            "stderr": run.outcome.streams.stderr,
            "stderr_truncated": run.outcome.streams.stderr_truncated,
            "stderr_sha256": run.outcome.streams.stderr_sha256,
            "stdout_ref": run.outcome.streams.stdout_ref,
            "stderr_ref": run.outcome.streams.stderr_ref,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "duration_ms": run.duration_ms,
            "completion_event_id": (
                UUID(run.completion_event_id) if run.completion_event_id else None
            ),
            "completion_delivered_at": run.completion_delivered_at,
            "delivery_attempts": run.delivery_attempts,
            "next_delivery_at": run.next_delivery_at,
            "last_delivery_error": run.last_delivery_error,
            "created_at": run.created_at or now,
            "updated_at": run.updated_at or now,
        }

    async def _lock_row(self, conn: Any, run_id: str) -> NumericalRun | None:
        try:
            parsed_id = UUID(str(run_id))
        except ValueError:
            return None
        cur = await conn.execute(
            f"SELECT {COLUMNS} FROM mcp_numerics.numerical_run "
            "WHERE id = %(run_id)s FOR UPDATE",
            {"run_id": parsed_id},
        )
        row = await cur.fetchone()
        return self._from_row(row) if row is not None else None

    async def _persist_state(self, conn: Any, run: NumericalRun) -> NumericalRun:
        params = self._params(run)
        cur = await conn.execute(UPDATE_SQL, params)
        row = await cur.fetchone()
        if row is None:
            raise RuntimeError("numerical_run row vanished during update")
        return self._from_row(row)

    async def insert_idempotent(self, candidate: NumericalRun) -> tuple[NumericalRun, bool]:
        pool = self._require_pool()
        async with pool.connection() as conn, conn.transaction():
            cur = await conn.execute(INSERT_SQL, self._params(candidate))
            inserted = await cur.fetchone()
            if inserted is not None:
                result = self._from_row(inserted)
                created = True
            else:
                cur = await conn.execute(
                    f"SELECT {COLUMNS} FROM mcp_numerics.numerical_run "
                    "WHERE tenant_id = %(tenant_id)s AND operation_id = %(operation_id)s",
                    {
                        "tenant_id": candidate.tenant_id,
                        "operation_id": candidate.operation_id,
                    },
                )
                existing = await cur.fetchone()
                if existing is None:
                    raise RuntimeError("idempotent insert conflict row missing")
                result = self._from_row(existing)
                created = False
        return result, created

    async def get_by_operation(self, tenant_id: str, operation_id: str) -> NumericalRun | None:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {COLUMNS} FROM mcp_numerics.numerical_run "
                "WHERE tenant_id = %(tenant_id)s AND operation_id = %(operation_id)s",
                {"tenant_id": tenant_id, "operation_id": operation_id},
            )
            row = await cur.fetchone()
        return self._from_row(row) if row is not None else None

    async def get_by_id(self, run_id: str) -> NumericalRun | None:
        try:
            parsed = UUID(str(run_id))
        except ValueError:
            return None
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {COLUMNS} FROM mcp_numerics.numerical_run WHERE id = %(id)s",
                {"id": parsed},
            )
            row = await cur.fetchone()
        return self._from_row(row) if row is not None else None

    async def get_scoped(
        self, run_id: str, tenant_id: str, session_id: str
    ) -> NumericalRun | None:
        try:
            parsed = UUID(str(run_id))
        except ValueError:
            return None
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {COLUMNS} FROM mcp_numerics.numerical_run "
                "WHERE id = %(id)s AND tenant_id = %(tenant_id)s "
                "AND session_id = %(session_id)s",
                {
                    "id": parsed,
                    "tenant_id": tenant_id,
                    "session_id": session_id,
                },
            )
            row = await cur.fetchone()
        return self._from_row(row) if row is not None else None

    async def save_submitted(self, run: NumericalRun) -> NumericalRun:
        saved, _created = await self.insert_idempotent(run)
        return saved

    async def save_snapshot(
        self, run_id: str, snapshot: JobSnapshot
    ) -> NumericalRun | None:
        pool = self._require_pool()
        async with pool.connection() as conn, conn.transaction():
            row = await self._lock_row(conn, run_id)
            if row is None:
                return None
            updated = row.apply_snapshot(snapshot)
            if updated == row:
                return row
            return await self._persist_state(conn, updated)

    async def mark_detached(self, run_id: str, now: datetime) -> NumericalRun | None:
        pool = self._require_pool()
        async with pool.connection() as conn, conn.transaction():
            row = await self._lock_row(conn, run_id)
            if row is None:
                return None
            updated = row.detach(now)
            if updated == row:
                return row
            return await self._persist_state(conn, updated)

    async def claim_next(
        self, worker_id: str, lease_seconds: float, now: datetime
    ) -> NumericalRun | None:
        pool = self._require_pool()
        expires_at = now + timedelta(seconds=max(1.0, float(lease_seconds)))
        async with pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                f"""
                    SELECT {COLUMNS} FROM mcp_numerics.numerical_run AS target
                    WHERE target.run_status = 'queued'
                      AND NOT EXISTS (
                          SELECT 1 FROM mcp_numerics.numerical_run AS active
                          WHERE active.worker_id = %(worker_id)s
                            AND active.run_status = 'running'
                      )
                    ORDER BY target.created_at ASC, target.id ASC
                    FOR UPDATE OF target SKIP LOCKED
                    LIMIT 1
                    """,
                {"worker_id": worker_id},
            )
            candidate_row = await cur.fetchone()
            if candidate_row is None:
                return None
            row = self._from_row(candidate_row)
            updated = row.mark_running(worker_id, str(uuid4()), expires_at, now)
            return await self._persist_state(conn, updated)

    async def heartbeat(
        self,
        run_id: str,
        lease_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
    ) -> datetime | None:
        try:
            parsed = UUID(str(run_id))
        except ValueError:
            return None
        expires_at = now + timedelta(seconds=max(1.0, float(lease_seconds)))
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE mcp_numerics.numerical_run
                SET lease_expires_at = %(expires)s, heartbeat_at = %(now)s,
                    updated_at = %(now)s
                WHERE id = %(run_id)s AND run_status = 'running'
                  AND lease_id = %(lease_id)s AND worker_id = %(worker_id)s
                RETURNING lease_expires_at
                """,
                {
                    "run_id": parsed,
                    "lease_id": lease_id,
                    "worker_id": worker_id,
                    "expires": expires_at,
                    "now": now,
                },
            )
            row = await cur.fetchone()
        return row["lease_expires_at"] if row is not None else None

    async def complete_from_worker(
        self,
        run_id: str,
        lease_id: str,
        worker_id: str,
        snapshot: JobSnapshot,
        now: datetime,
    ) -> tuple[NumericalRun | None, str]:
        if snapshot.run_status not in (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.TIMEOUT,
        ):
            return None, "invalid_status"
        pool = self._require_pool()
        async with pool.connection() as conn, conn.transaction():
            row = await self._lock_row(conn, run_id)
            if row is None:
                return None, "not_found"
            if row.is_terminal():
                if lease_id and row.lease.lease_id == lease_id:
                    return row, "already_terminal"
                return row, "lease_lost"
            if not row.lease.held_by(worker_id, lease_id or ""):
                return row, "lease_lost"
            snapshot_started = snapshot.started_at or row.started_at
            aligned = JobSnapshot(
                job_id=snapshot.job_id,
                run_id=snapshot.run_id,
                run_status=snapshot.run_status,
                exit_code=snapshot.exit_code,
                result=snapshot.result,
                metrics=snapshot.metrics,
                result_sha256=snapshot.result_sha256,
                result_truncated=snapshot.result_truncated,
                stdout=snapshot.stdout,
                stderr=snapshot.stderr,
                stdout_truncated=snapshot.stdout_truncated,
                stderr_truncated=snapshot.stderr_truncated,
                stdout_sha256=snapshot.stdout_sha256,
                stderr_sha256=snapshot.stderr_sha256,
                stdout_ref=snapshot.stdout_ref,
                stderr_ref=snapshot.stderr_ref,
                started_at=snapshot_started,
                finished_at=snapshot.finished_at or now,
                duration_ms=snapshot.duration_ms,
                error_kind=snapshot.error_kind,
                error_message=snapshot.error_message,
                worker_id=row.lease.worker_id,
                image_digest=snapshot.image_digest,
                environment_lock_hash=snapshot.environment_lock_hash,
            )
            updated = row.apply_snapshot(aligned, now)
            persisted = await self._persist_state(conn, updated)
            return persisted, "applied"

    async def reconcile_leases(
        self, now: datetime, missing_lease_kind: str = "interrupted"
    ) -> list[NumericalRun]:
        pool = self._require_pool()
        reaped: list[NumericalRun] = []
        async with pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                """
                    SELECT id FROM mcp_numerics.numerical_run
                    WHERE run_status = 'running'
                      AND (lease_expires_at IS NULL OR lease_expires_at <= %(now)s)
                    ORDER BY created_at ASC
                    FOR UPDATE SKIP LOCKED
                    """,
                {"now": now},
            )
            ids = [row["id"] for row in await cur.fetchall()]
            for row_id in ids:
                row = await self._lock_row(conn, str(row_id))
                if row is None:
                    continue
                if row.lease.lease_expires_at is None:
                    updated = row.mark_lost(
                        now,
                        error_kind=missing_lease_kind,
                        message="运行缺少有效租约，服务端对账后终止本次运行",
                    )
                else:
                    updated = row.mark_lost(
                        now,
                        error_kind=ERROR_WORKER_LOST,
                        message="求解工作进程失联或租约超时，本次运行已终止",
                    )
                reaped.append(await self._persist_state(conn, updated))
        return reaped

    async def cancel(self, run_id: str, now: datetime) -> None:
        pool = self._require_pool()
        async with pool.connection() as conn, conn.transaction():
            row = await self._lock_row(conn, run_id)
            if row is None or row.is_terminal():
                return
            updated = row.mark_lost(
                now,
                error_kind=ERROR_INTERRUPTED,
                message="本次运行已在计算池内部终止",
            )
            await self._persist_state(conn, updated)

    async def due_deliveries(self, now: datetime, limit: int = 50) -> list[NumericalRun]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT {COLUMNS} FROM mcp_numerics.numerical_run
                WHERE completion_event_id IS NOT NULL
                  AND completion_delivered_at IS NULL
                  AND (next_delivery_at IS NULL OR next_delivery_at <= %(now)s)
                ORDER BY next_delivery_at NULLS FIRST, created_at ASC
                LIMIT %(limit)s
                """,
                {"now": now, "limit": max(1, min(int(limit), 500))},
            )
            rows = await cur.fetchall()
        return [self._from_row(row) for row in rows]

    async def mark_delivery_delivered(
        self, run_id: str, completion_event_id: str, now: datetime
    ) -> bool:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE mcp_numerics.numerical_run
                SET completion_delivered_at = %(now)s, last_delivery_error = NULL,
                    updated_at = %(now)s
                WHERE id = %(run_id)s AND completion_event_id = %(event_id)s
                  AND completion_delivered_at IS NULL
                RETURNING id
                """,
                {
                    "now": now,
                    "run_id": UUID(run_id),
                    "event_id": UUID(completion_event_id),
                },
            )
            row = await cur.fetchone()
        return row is not None

    async def mark_delivery_failed(
        self,
        run_id: str,
        completion_event_id: str,
        attempts: int,
        next_delivery_at: datetime,
        error: str,
    ) -> None:
        pool = self._require_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                UPDATE mcp_numerics.numerical_run
                SET delivery_attempts = %(attempts)s, next_delivery_at = %(next_at)s,
                    last_delivery_error = %(error)s, updated_at = %(updated)s
                WHERE id = %(run_id)s AND completion_event_id = %(event_id)s
                  AND completion_delivered_at IS NULL
                """,
                {
                    "attempts": int(attempts),
                    "next_at": next_delivery_at,
                    "error": error[:2000],
                    "updated": next_delivery_at,
                    "run_id": UUID(run_id),
                    "event_id": UUID(completion_event_id),
                },
            )

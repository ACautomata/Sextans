from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from numerics.application.solving.model import (
    ERROR_WORKER_LOST,
    JobHandle,
    JobSnapshot,
    NumericalRun,
    RunStatus,
    SolverJobSpec,
)
from numerics.application.solving.repository import RunRepository


class InMemoryRunRepository:
    """In-memory RunRepository double mirroring transactional queue semantics."""

    def __init__(self) -> None:
        self._rows: dict[str, NumericalRun] = {}
        self._lock = asyncio.Lock()

    async def insert_idempotent(
        self, candidate: NumericalRun
    ) -> tuple[NumericalRun, bool]:
        async with self._lock:
            for row in self._rows.values():
                if (
                    row.tenant_id == candidate.tenant_id
                    and row.operation_id == candidate.operation_id
                ):
                    return row, False
            self._rows[candidate.id] = candidate
            return candidate, True

    async def get_by_operation(
        self, tenant_id: str, operation_id: str
    ) -> NumericalRun | None:
        for row in list(self._rows.values()):
            if row.tenant_id == tenant_id and row.operation_id == operation_id:
                return row
        return None

    async def get_by_id(self, run_id: str) -> NumericalRun | None:
        return self._rows.get(run_id)

    async def get_scoped(
        self, run_id: str, tenant_id: str, session_id: str
    ) -> NumericalRun | None:
        row = self._rows.get(run_id)
        if row is None or row.tenant_id != tenant_id or row.session_id != session_id:
            return None
        return row

    async def cancel(self, run_id: str, now: datetime) -> None:
        async with self._lock:
            row = self._rows.get(run_id)
            if row is not None and not row.is_terminal():
                self._rows[run_id] = row.mark_lost(
                    now,
                    error_kind="interrupted",
                    message="本次运行已在计算池内部终止",
                )

    async def save_submitted(self, run: NumericalRun) -> NumericalRun:
        async with self._lock:
            self._rows[run.id] = run
            return run

    async def save_snapshot(
        self, run_id: str, snapshot: JobSnapshot
    ) -> NumericalRun | None:
        async with self._lock:
            row = self._rows.get(run_id)
            if row is None:
                return None
            updated = row.apply_snapshot(snapshot)
            self._rows[run_id] = updated
            return updated

    async def mark_detached(self, run_id: str, now: datetime) -> NumericalRun | None:
        async with self._lock:
            row = self._rows.get(run_id)
            if row is None:
                return None
            updated = row.detach(now)
            self._rows[run_id] = updated
            return updated

    async def claim_next(
        self, worker_id: str, lease_seconds: float, now: datetime
    ) -> NumericalRun | None:
        async with self._lock:
            busy = any(
                r.lease.worker_id == worker_id and r.run_status == RunStatus.RUNNING
                for r in self._rows.values()
            )
            if busy:
                return None
            queued = sorted(
                (r for r in self._rows.values() if r.run_status == RunStatus.QUEUED),
                key=lambda r: (r.created_at or datetime.min.replace(tzinfo=UTC), r.id),
            )
            if not queued:
                return None
            expires = now + timedelta(seconds=max(1.0, float(lease_seconds)))
            updated = queued[0].mark_running(worker_id, str(uuid4()), expires, now)
            self._rows[updated.id] = updated
            return updated

    async def heartbeat(
        self,
        run_id: str,
        lease_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
    ) -> datetime | None:
        async with self._lock:
            row = self._rows.get(run_id)
            if (
                row is None
                or row.run_status != RunStatus.RUNNING
                or row.lease.lease_id != lease_id
                or row.lease.worker_id != worker_id
            ):
                return None
            expires = now + timedelta(seconds=max(1.0, float(lease_seconds)))
            self._rows[run_id] = replace(
                row,
                lease=replace(row.lease, lease_expires_at=expires, heartbeat_at=now),
                updated_at=now,
            )
            return expires

    async def complete_from_worker(
        self,
        run_id: str,
        lease_id: str,
        worker_id: str,
        snapshot: JobSnapshot,
        now: datetime,
    ) -> tuple[NumericalRun | None, str]:
        async with self._lock:
            row = self._rows.get(run_id)
            if row is None:
                return None, "not_found"
            if snapshot.run_status not in (
                RunStatus.SUCCEEDED,
                RunStatus.FAILED,
                RunStatus.TIMEOUT,
            ):
                return row, "invalid_status"
            if row.is_terminal():
                if lease_id and row.lease.lease_id == lease_id:
                    return row, "already_terminal"
                return row, "lease_lost"
            if not row.lease.held_by(worker_id, lease_id or ""):
                return row, "lease_lost"
            updated = row.apply_snapshot(snapshot)
            self._rows[run_id] = updated
            return updated, "applied"

    async def reconcile_leases(
        self, now: datetime, missing_lease_kind: str = "interrupted"
    ) -> list[NumericalRun]:
        reaped: list[NumericalRun] = []
        async with self._lock:
            for key, row in list(self._rows.items()):
                if row.run_status != RunStatus.RUNNING:
                    continue
                if row.lease.lease_expires_at is None:
                    updated = row.mark_lost(
                        now,
                        error_kind=missing_lease_kind,
                        message="运行缺少有效租约，服务端对账后终止本次运行",
                    )
                elif row.lease.lease_expires_at <= now:
                    updated = row.mark_lost(
                        now,
                        error_kind=ERROR_WORKER_LOST,
                        message="求解工作进程失联或租约超时，本次运行已终止",
                    )
                else:
                    continue
                self._rows[key] = updated
                reaped.append(updated)
        return reaped

    async def due_deliveries(
        self, now: datetime, limit: int = 50
    ) -> list[NumericalRun]:
        due = [
            r
            for r in self._rows.values()
            if r.completion_event_id is not None
            and r.completion_delivered_at is None
            and (r.next_delivery_at is None or r.next_delivery_at <= now)
        ]
        return due[:limit]

    async def mark_delivery_delivered(
        self, run_id: str, completion_event_id: str, now: datetime
    ) -> bool:
        async with self._lock:
            row = self._rows.get(run_id)
            if (
                row is None
                or row.completion_event_id != completion_event_id
                or row.completion_delivered_at is not None
            ):
                return False
            self._rows[run_id] = replace(
                row, completion_delivered_at=now, last_delivery_error=None, updated_at=now
            )
            return True

    async def mark_delivery_failed(
        self,
        run_id: str,
        completion_event_id: str,
        attempts: int,
        next_delivery_at: datetime,
        error: str,
    ) -> None:
        async with self._lock:
            row = self._rows.get(run_id)
            if (
                row is None
                or row.completion_event_id != completion_event_id
                or row.completion_delivered_at is not None
            ):
                return
            self._rows[run_id] = replace(
                row,
                delivery_attempts=attempts,
                next_delivery_at=next_delivery_at,
                last_delivery_error=error,
                updated_at=datetime.now(UTC),
            )


@dataclass(frozen=True)
class SolverScript:
    succeed_after_polls: int | None = None
    succeed_delay_seconds: float | None = None
    result: Any = None
    metrics: dict[str, float] | None = None
    fail_kind: str | None = None


class ScriptedSolverBackend:
    """Protocol fake SolverBackend with deterministic completion scripts."""

    def __init__(
        self,
        repository: RunRepository,
        succeed_after_polls: int | None = None,
        succeed_delay_seconds: float | None = None,
        result: Any = None,
        metrics: dict[str, float] | None = None,
        fail_kind: str | None = None,
    ) -> None:
        self._repository = repository
        self._script = SolverScript(
            succeed_after_polls=succeed_after_polls,
            succeed_delay_seconds=succeed_delay_seconds,
            result={"root": 2.0} if result is None else result,
            metrics={"root": 2.0} if metrics is None else metrics,
            fail_kind=fail_kind,
        )
        self.submitted_specs: list[SolverJobSpec] = []
        self.cancelled_jobs: list[str] = []
        self.get_job_calls: dict[str, int] = {}
        self.snapshots: dict[str, JobSnapshot] = {}
        self._created_monotonic: dict[str, float] = {}
        self._images: dict[str, tuple[str, str]] = {}
        self.fail_submit_with: Exception | None = None

    def snapshot(
        self,
        job_id: str,
        run_status: RunStatus,
        result: Any = None,
        metrics: dict[str, float] | None = None,
        error_kind: str | None = None,
        error_message: str | None = None,
        exit_code: int | None = 0,
    ) -> None:
        terminal = run_status in (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.TIMEOUT,
        )
        self.snapshots[job_id] = JobSnapshot(
            job_id=job_id,
            run_id=job_id,
            run_status=run_status,
            exit_code=exit_code,
            result=result,
            metrics=metrics,
            stdout="out",
            stderr="",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC) if terminal else None,
            duration_ms=12 if terminal else None,
            error_kind=error_kind,
            error_message=error_message,
            worker_id="fake-worker",
            image_digest=self._images.get(job_id, ("sha256:fake", "lock-hash"))[0],
            environment_lock_hash=self._images.get(job_id, ("sha256:fake", "lock-hash"))[1],
        )

    async def submit_job(self, spec: SolverJobSpec) -> JobHandle:
        if self.fail_submit_with is not None:
            raise self.fail_submit_with
        candidate = NumericalRun.from_job_spec(spec, now=datetime.now(UTC))
        row, created = await self._repository.insert_idempotent(candidate)
        if created:
            self.submitted_specs.append(spec)
        self.get_job_calls[spec.job_id] = 0
        self._created_monotonic[spec.job_id] = asyncio.get_running_loop().time()
        self._images[spec.job_id] = (
            spec.image_digest or 'sha256:fake',
            spec.environment_lock_hash or 'lock-hash',
        )
        self.snapshots[spec.job_id] = JobSnapshot(
            job_id=spec.job_id,
            run_id=spec.run_id,
            run_status=RunStatus.QUEUED,
            worker_id=None,
        )
        return JobHandle(
            job_id=row.id,
            run_id=row.id,
            backend=row.solver_backend,
            run_status=row.run_status,
        )

    async def get_job(self, job_id: str) -> JobSnapshot:
        current = self.get_job_calls.get(job_id, 0) + 1
        self.get_job_calls[job_id] = current
        existing = self.snapshots[job_id]
        if existing.run_status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.TIMEOUT):
            return existing
        loop_time = asyncio.get_running_loop().time()
        elapsed = loop_time - self._created_monotonic[job_id]
        due_by_polls = (
            self._script.succeed_after_polls is not None
            and current > self._script.succeed_after_polls
        )
        due_by_delay = (
            self._script.succeed_delay_seconds is not None
            and elapsed >= self._script.succeed_delay_seconds
        )
        if self._script.fail_kind is not None:
            self.snapshot(
                job_id,
                RunStatus.FAILED,
                error_kind=self._script.fail_kind,
                error_message="脚本以非零退出码结束",
                exit_code=3,
            )
            return self.snapshots[job_id]
        if due_by_polls or due_by_delay:
            self.snapshot(
                job_id,
                RunStatus.SUCCEEDED,
                result=self._script.result,
                metrics=self._script.metrics,
                exit_code=0,
            )
            return self.snapshots[job_id]
        return JobSnapshot(
            job_id=job_id,
            run_id=existing.run_id,
            run_status=RunStatus.RUNNING,
            started_at=datetime.now(UTC),
            worker_id="fake-worker",
        )

    async def cancel_job(self, job_id: str) -> None:
        self.cancelled_jobs.append(job_id)


__all__ = ["InMemoryRunRepository", "ScriptedSolverBackend"]

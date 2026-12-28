from __future__ import annotations

from datetime import datetime
from typing import Protocol

from numerics.application.solving.model import (
    CompletionEvent,
    JobHandle,
    JobSnapshot,
    NumericalRun,
    SolverJobSpec,
)


class SolverBackend(Protocol):
    """Formal solver execution backend port (inner depends only on this seam)."""

    async def submit_job(self, spec: SolverJobSpec) -> JobHandle:
        ...

    async def get_job(self, job_id: str) -> JobSnapshot:
        ...

    async def cancel_job(self, job_id: str) -> None:
        ...


class RunRepository(Protocol):
    """Persistence and transactional queue/lease port for numerical runs."""

    async def insert_idempotent(self, candidate: NumericalRun) -> tuple[NumericalRun, bool]:
        ...

    async def get_by_operation(self, tenant_id: str, operation_id: str) -> NumericalRun | None:
        ...

    async def get_by_id(self, run_id: str) -> NumericalRun | None:
        ...

    async def get_scoped(
        self, run_id: str, tenant_id: str, session_id: str
    ) -> NumericalRun | None:
        ...

    async def save_submitted(self, run: NumericalRun) -> NumericalRun:
        ...

    async def cancel(self, run_id: str, now: datetime) -> None:
        ...

    async def save_snapshot(self, run_id: str, snapshot: JobSnapshot) -> NumericalRun | None:
        ...

    async def mark_detached(self, run_id: str, now: datetime) -> NumericalRun | None:
        ...

    async def claim_next(
        self, worker_id: str, lease_seconds: float, now: datetime
    ) -> NumericalRun | None:
        ...

    async def heartbeat(
        self,
        run_id: str,
        lease_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
    ) -> datetime | None:
        ...

    async def complete_from_worker(
        self,
        run_id: str,
        lease_id: str,
        worker_id: str,
        snapshot: JobSnapshot,
        now: datetime,
    ) -> tuple[NumericalRun | None, str]:
        ...

    async def reconcile_leases(
        self, now: datetime, missing_lease_kind: str = "interrupted"
    ) -> list[NumericalRun]:
        ...

    async def due_deliveries(self, now: datetime, limit: int = 50) -> list[NumericalRun]:
        ...

    async def mark_delivery_delivered(
        self, run_id: str, completion_event_id: str, now: datetime
    ) -> bool:
        ...

    async def mark_delivery_failed(
        self,
        run_id: str,
        completion_event_id: str,
        attempts: int,
        next_delivery_at: datetime,
        error: str,
    ) -> None:
        ...


class CompletionPublisher(Protocol):
    async def publish(self, event: CompletionEvent) -> None:
        ...

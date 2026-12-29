from __future__ import annotations

from datetime import UTC, datetime

from numerics.application.solving.model import (
    JobHandle,
    JobSnapshot,
    NumericalRun,
    RunNotFoundError,
    SolverJobSpec,
)
from numerics.application.solving.repository import RunRepository


class WorkerPoolSolverBackend:
    """Default SolverBackend adapter owning persistence of runs in the pool queue."""

    def __init__(
        self,
        repository: RunRepository,
        backend_name: str = "worker_pool",
    ) -> None:
        self._repository = repository
        self._backend_name = backend_name

    async def submit_job(self, spec: SolverJobSpec) -> JobHandle:
        candidate = NumericalRun.from_job_spec(
            spec, now=datetime.now(UTC), backend_name=self._backend_name
        )
        row, _created = await self._repository.insert_idempotent(candidate)
        return JobHandle(
            job_id=row.id,
            run_id=row.id,
            backend=row.solver_backend,
            worker_id=row.lease.worker_id,
            run_status=row.run_status,
        )

    async def get_job(self, job_id: str) -> JobSnapshot:
        row = await self._repository.get_by_id(job_id)
        if row is None:
            raise RunNotFoundError("未找到指定的数值计算运行")
        return row.to_job_snapshot()

    async def cancel_job(self, job_id: str) -> None:
        await self._repository.cancel(job_id, datetime.now(UTC))

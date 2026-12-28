from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import uuid4

from numerics.application.solving.model import (
    JobHandle,
    JobSnapshot,
    NumericalRun,
    RunLifecycle,
    RunNotFoundError,
    RunStatus,
    SolverJobSpec,
    canonical_codec,
)
from numerics.application.solving.repository import RunRepository


class WorkerPoolSolverBackend:
    """Default SolverBackend adapter backed by mcp_numerics.numerical_run and leases."""

    def __init__(
        self,
        repository: RunRepository,
        lifecycle: RunLifecycle | None = None,
        backend_name: str = "worker_pool",
    ) -> None:
        self._repository = repository
        self._lifecycle = lifecycle or RunLifecycle()
        self._backend_name = backend_name

    async def submit_job(self, spec: SolverJobSpec) -> JobHandle:
        now = datetime.now(UTC)
        params_sha = spec.params_sha256 or hashlib.sha256(
            canonical_codec.encode(spec.params).encode("utf-8")
        ).hexdigest()
        code_sha = spec.code_sha256 or hashlib.sha256(spec.code.encode("utf-8")).hexdigest()
        run_id = spec.run_id or str(uuid4())
        candidate = NumericalRun(
            id=run_id,
            operation_id=spec.operation_id,
            tenant_id=spec.tenant_id,
            session_id=spec.session_id,
            user_id=spec.user_id,
            actor_kind=spec.actor_kind,
            actor_id=spec.actor_id,
            tool_call_id=spec.tool_call_id,
            code=spec.code,
            code_sha256=code_sha,
            params=spec.params,
            params_sha256=params_sha,
            request_hash=spec.request_hash or code_sha,
            requested_resources=spec.requested_resources,
            resources=spec.resources,
            walltime_seconds=spec.resources.walltime_seconds,
            run_status=RunStatus.QUEUED,
            result_kind=spec.result_kind,
            detached=spec.detached,
            solver_backend=spec.solver_backend or self._backend_name,
            image_digest=spec.image_digest,
            environment_lock_hash=spec.environment_lock_hash,
            created_at=now,
            updated_at=now,
        )
        row, _created = await self._repository.insert_idempotent(candidate)
        return JobHandle(
            job_id=row.id,
            run_id=row.id,
            backend=row.solver_backend,
            worker_id=row.worker_id,
            run_status=row.run_status,
        )

    async def get_job(self, job_id: str) -> JobSnapshot:
        row = await self._repository.get_by_id(job_id)
        if row is None:
            raise RunNotFoundError("未找到指定的数值计算运行")
        return self._lifecycle.to_job_snapshot(row)

    async def cancel_job(self, job_id: str) -> None:
        await self._repository.cancel(job_id, datetime.now(UTC))

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4

from numerics.application.solving.model import (
    ERROR_INFRASTRUCTURE,
    VALID_ACTOR_KINDS,
    CompletionEvent,
    InvalidSolveInput,
    NumericalRun,
    ResourcePolicy,
    RunLifecycle,
    RunNotFoundError,
    SolveIdentity,
)
from numerics.application.solving.repository import (
    CompletionPublisher,
    RunRepository,
    SolverBackend,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SolveRunOptions:
    poll_interval_seconds: float = 0.05
    image_digest: str = ""
    environment_lock_hash: str = ""
    solver_backend: str = "worker_pool"


@dataclass(frozen=True)
class DeliveryPolicy:
    base_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 30.0
    batch_limit: int = 50


class SolveOperation(Protocol):
    async def execute(
        self,
        claims: Mapping[str, Any],
        *,
        code: Any,
        params: Any = None,
        resources: Any = None,
        timeout: Any = 60,
        run_in_background: Any = False,
        operation_id: Any = None,
        tool_call_id: Any = None,
    ) -> dict[str, Any]:
        ...


class RunResultQuery(Protocol):
    async def execute(
        self, claims: Mapping[str, Any], run_id: Any
    ) -> dict[str, Any]:
        ...


class SolveModelUseCase:
    """Orchestrates admission, idempotent submission, foreground wait and detach."""

    def __init__(
        self,
        repository: RunRepository,
        backend: SolverBackend,
        policy: ResourcePolicy,
        lifecycle: RunLifecycle | None = None,
        options: SolveRunOptions | None = None,
    ) -> None:
        self._repo = repository
        self._backend = backend
        self._policy = policy
        self._lifecycle = lifecycle or RunLifecycle()
        self._options = options or SolveRunOptions()
        self._submit_lock = asyncio.Lock()

    async def execute(
        self,
        claims: Mapping[str, Any],
        *,
        code: Any,
        params: Any = None,
        resources: Any = None,
        timeout: Any = 60,
        run_in_background: Any = False,
        operation_id: Any = None,
        tool_call_id: Any = None,
    ) -> dict[str, Any]:
        identity = SolveIdentity.from_claims(claims)
        identity.authorize_solve()
        op_id = self._resolve_operation_id(operation_id)
        resolved_tool_call_id = self._resolve_tool_call_id(claims, tool_call_id)
        identity = identity.with_tool_call_id(resolved_tool_call_id)
        validated = self._policy.validate_request(
            code, params, resources, timeout, run_in_background
        )
        req_hash = validated.request_hash()
        requested_raw = dict(resources) if isinstance(resources, dict) else {}

        async with self._submit_lock:
            existing = await self._repo.get_by_operation(identity.tenant_id, op_id)
            if existing is not None:
                if existing.request_hash != req_hash:
                    raise InvalidSolveInput(
                        "相同 operation_id 已对应不同的代码、参数或资源配置",
                        "idempotency_conflict",
                        details={"operation_id": op_id},
                    )
                row = existing
            else:
                now = datetime.now(UTC)
                candidate = NumericalRun(
                    id=str(uuid4()),
                    operation_id=op_id,
                    tenant_id=identity.tenant_id,
                    session_id=identity.session_id,
                    user_id=identity.user_id,
                    actor_kind=identity.actor_kind,
                    actor_id=identity.actor_id,
                    tool_call_id=identity.tool_call_id,
                    code=validated.code,
                    code_sha256=validated.code_sha256(),
                    params=validated.params,
                    params_sha256=validated.params_sha256(),
                    request_hash=req_hash,
                    requested_resources=requested_raw,
                    resources=validated.effective_resources,
                    walltime_seconds=validated.effective_resources.walltime_seconds,
                    detached=validated.run_in_background,
                    solver_backend=self._options.solver_backend,
                    image_digest=self._options.image_digest,
                    environment_lock_hash=self._options.environment_lock_hash,
                    created_at=now,
                    updated_at=now,
                )
                await self._backend.submit_job(self._lifecycle.to_job_spec(candidate))
                row, created = await self._repo.insert_idempotent(candidate)
                if not created and row.request_hash != req_hash:
                    raise InvalidSolveInput(
                        "相同 operation_id 已对应不同的代码、参数或资源配置",
                        "idempotency_conflict",
                        details={"operation_id": op_id},
                    )

        if self._lifecycle.is_terminal(row):
            return self._lifecycle.terminal_data(row, "solve_model")

        if validated.run_in_background:
            detached_row = await self._ensure_detached(row)
            if self._lifecycle.is_terminal(detached_row):
                return self._lifecycle.terminal_data(detached_row, "solve_model")
            return self._lifecycle.pending_data(detached_row)

        deadline = time.monotonic() + float(validated.timeout)
        while True:
            snapshot = await self._backend.get_job(row.id)
            saved = await self._repo.save_snapshot(row.id, snapshot)
            if saved is not None:
                row = saved
            if self._lifecycle.is_terminal(row):
                return self._lifecycle.terminal_data(row, "solve_model")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self._options.poll_interval_seconds, remaining))

        final_row = await self._ensure_detached(row)
        if self._lifecycle.is_terminal(final_row):
            return self._lifecycle.terminal_data(final_row, "solve_model")
        return self._lifecycle.pending_data(final_row)

    async def _ensure_detached(self, row: NumericalRun) -> NumericalRun:
        updated = await self._repo.mark_detached(row.id, datetime.now(UTC))
        return updated or row

    @staticmethod
    def _resolve_operation_id(raw: Any) -> str:
        if raw is None:
            return f"solve:{uuid4()}"
        if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > 200:
            raise InvalidSolveInput(
                "operation_id 必须为非空且不超过 200 字符的字符串",
                "invalid_operation_id",
            )
        return raw.strip()

    @staticmethod
    def _resolve_tool_call_id(claims: Mapping[str, Any], raw: Any) -> str:
        value = raw if raw is not None else claims.get("tool_call_id", "")
        if value is None:
            return ""
        if not isinstance(value, str) or len(value) > 200:
            raise InvalidSolveInput("tool_call_id 必须为字符串", "invalid_tool_call_id")
        return value.strip()


class GetRunResultUseCase:
    """Single-shot non-blocking scoped read of one numerical run."""

    def __init__(
        self, repository: RunRepository, lifecycle: RunLifecycle | None = None
    ) -> None:
        self._repo = repository
        self._lifecycle = lifecycle or RunLifecycle()

    async def execute(
        self, claims: Mapping[str, Any], run_id: Any
    ) -> dict[str, Any]:
        identity = SolveIdentity.from_claims(claims)
        if not isinstance(run_id, str) or not run_id.strip():
            raise InvalidSolveInput("run_id 必须为非空字符串", "invalid_run_id")
        row = await self._repo.get_scoped(
            run_id.strip(), identity.tenant_id, identity.session_id
        )
        if row is None:
            raise RunNotFoundError("未找到指定的数值计算运行，或无权访问该运行")
        return self._lifecycle.view_data(row, "get_run_result")


class DeliveryCoordinator:
    """Retries transactional completion obligations with fixed event_id backoff."""

    def __init__(
        self,
        repository: RunRepository,
        publisher: CompletionPublisher,
        lifecycle: RunLifecycle | None = None,
        policy: DeliveryPolicy | None = None,
    ) -> None:
        self._repo = repository
        self._publisher = publisher
        self._lifecycle = lifecycle or RunLifecycle()
        self._policy = policy or DeliveryPolicy()

    def build_event(self, run: NumericalRun) -> CompletionEvent:
        actor_kind = (
            run.actor_kind if run.actor_kind in VALID_ACTOR_KINDS else "main_assistant"
        )
        is_infra = run.error_kind == ERROR_INFRASTRUCTURE
        event_type = "mcp.operation.failed" if is_infra else "mcp.operation.completed"
        output = (
            None
            if is_infra
            else self._lifecycle.terminal_data(run, tool_name="solve_model")
        )
        error = (
            {
                "code": "UPSTREAM_UNAVAILABLE",
                "message": run.error_message or "数值计算基础设施故障",
                "retryable": False,
                "details": {"run_id": run.id, "error_kind": run.error_kind},
            }
            if is_infra
            else None
        )
        return CompletionEvent(
            event_id=str(run.completion_event_id or ""),
            tenant_id=run.tenant_id,
            user_id=run.user_id,
            session_id=run.session_id,
            actor_kind=actor_kind,
            actor_id=run.actor_id,
            run_id=run.id,
            operation_id=run.operation_id,
            tool_call_id=run.tool_call_id,
            event_type=event_type,
            output=output,
            error=error,
        )

    def backoff_seconds(self, attempts: int) -> float:
        exponent = max(0, min(int(attempts), 10))
        return min(
            self._policy.max_backoff_seconds,
            self._policy.base_backoff_seconds * (2**exponent),
        )

    async def dispatch_once(self, now: datetime | None = None) -> int:
        clock = now or datetime.now(UTC)
        rows = await self._repo.due_deliveries(clock, self._policy.batch_limit)
        delivered = 0
        for run in rows:
            if not run.completion_event_id:
                continue
            try:
                await self._publisher.publish(self.build_event(run))
            except Exception as exc:
                next_at = clock + timedelta(seconds=self.backoff_seconds(run.delivery_attempts))
                await self._repo.mark_delivery_failed(
                    run.id,
                    run.completion_event_id,
                    run.delivery_attempts + 1,
                    next_at,
                    f"{type(exc).__name__}: {exc}",
                )
                logger.warning(
                    "completion delivery failed run_id=%s attempt=%s",
                    run.id,
                    run.delivery_attempts + 1,
                )
                continue
            if await self._repo.mark_delivery_delivered(
                run.id, run.completion_event_id, datetime.now(UTC)
            ):
                delivered += 1
        return delivered

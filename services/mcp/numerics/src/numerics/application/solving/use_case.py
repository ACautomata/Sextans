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
    DEFAULT_INLINE_RESULT_MAX_BYTES,
    ERROR_INFRASTRUCTURE,
    VALID_ACTOR_KINDS,
    CompletionEvent,
    InvalidSolveInput,
    NumericalRun,
    ResourcePolicy,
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
    inline_result_max_bytes: int = DEFAULT_INLINE_RESULT_MAX_BYTES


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
        options: SolveRunOptions | None = None,
    ) -> None:
        self._repo = repository
        self._backend = backend
        self._policy = policy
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

        async with self._submit_lock:
            existing = await self._repo.get_by_operation(identity.tenant_id, op_id)
            if existing is not None:
                existing.ensure_request_matches(req_hash)
                row = existing
            else:
                spec = validated.to_job_spec(
                    identity,
                    job_id=str(uuid4()),
                    operation_id=op_id,
                    image_digest=self._options.image_digest,
                    environment_lock_hash=self._options.environment_lock_hash,
                    solver_backend=self._options.solver_backend,
                )
                handle = await self._backend.submit_job(spec)
                persisted = await self._repo.get_by_id(handle.run_id)
                if persisted is None:
                    persisted = await self._repo.get_by_operation(identity.tenant_id, op_id)
                if persisted is None:
                    raise RuntimeError("数值计算作业已提交但运行记录未落库")
                persisted.ensure_request_matches(req_hash)
                row = persisted

        if row.is_terminal():
            return row.terminal_data(
                "solve_model", self._options.inline_result_max_bytes
            )

        if validated.run_in_background:
            detached_row = await self._ensure_detached(row)
            if detached_row.is_terminal():
                return detached_row.terminal_data(
                    "solve_model", self._options.inline_result_max_bytes
                )
            return detached_row.pending_data()

        deadline = time.monotonic() + float(validated.timeout)
        while True:
            snapshot = await self._backend.get_job(row.id)
            saved = await self._repo.save_snapshot(row.id, snapshot)
            if saved is not None:
                row = saved
            if row.is_terminal():
                return row.terminal_data(
                    "solve_model", self._options.inline_result_max_bytes
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self._options.poll_interval_seconds, remaining))

        final_row = await self._ensure_detached(row)
        if final_row.is_terminal():
            return final_row.terminal_data(
                "solve_model", self._options.inline_result_max_bytes
            )
        return final_row.pending_data()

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
        self,
        repository: RunRepository,
        inline_result_max_bytes: int = DEFAULT_INLINE_RESULT_MAX_BYTES,
    ) -> None:
        self._repo = repository
        self._inline_result_max_bytes = inline_result_max_bytes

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
        return row.view_data(
            "get_run_result", inline_result_max_bytes=self._inline_result_max_bytes
        )


class DeliveryCoordinator:
    """Retries transactional completion obligations with fixed event_id backoff."""

    def __init__(
        self,
        repository: RunRepository,
        publisher: CompletionPublisher,
        policy: DeliveryPolicy | None = None,
        inline_result_max_bytes: int = DEFAULT_INLINE_RESULT_MAX_BYTES,
    ) -> None:
        self._repo = repository
        self._publisher = publisher
        self._policy = policy or DeliveryPolicy()
        self._inline_result_max_bytes = inline_result_max_bytes

    def build_event(self, run: NumericalRun) -> CompletionEvent:
        actor_kind = (
            run.actor_kind if run.actor_kind in VALID_ACTOR_KINDS else "main_assistant"
        )
        is_infra = run.outcome.error_kind == ERROR_INFRASTRUCTURE
        event_type = "mcp.operation.failed" if is_infra else "mcp.operation.completed"
        output = (
            None
            if is_infra
            else run.terminal_data("solve_model", self._inline_result_max_bytes)
        )
        error = (
            {
                "code": "UPSTREAM_UNAVAILABLE",
                "message": run.outcome.error_message or "数值计算基础设施故障",
                "retryable": False,
                "details": {"run_id": run.id, "error_kind": run.outcome.error_kind},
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

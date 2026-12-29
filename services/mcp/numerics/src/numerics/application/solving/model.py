from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4

MAX_CODE_LENGTH = 100_000
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 120

ERROR_NON_ZERO_EXIT = "non_zero_exit"
ERROR_TIMEOUT = "timeout"
ERROR_MISSING_RESULT = "missing_result"
ERROR_INVALID_RESULT = "invalid_result"
ERROR_NON_FINITE_VALUE = "non_finite_value"
ERROR_INTERRUPTED = "interrupted"
ERROR_WORKER_LOST = "worker_lost"
ERROR_INFRASTRUCTURE = "infrastructure_error"

VALID_ACTOR_KINDS = frozenset({"user", "main_assistant", "teammate", "mcp", "system"})


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMEOUT = "timeout"


TERMINAL_STATUSES = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.TIMEOUT})


class CanonicalCodec:
    def encode(self, value: Any) -> str:
        return json.dumps(
            value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )


canonical_codec = CanonicalCodec()


class SolverDomainError(Exception):
    """Base domain error carrying a stable Chinese message."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class InvalidSolveInput(SolverDomainError):
    """Domain validation failure mapped to the INVALID_INPUT error envelope."""

    def __init__(
        self,
        message: str,
        category: str = "invalid_input",
        details: Mapping[str, Any] | None = None,
        code: str = "INVALID_INPUT",
    ) -> None:
        merged: dict[str, Any] = dict(details or {})
        merged["category"] = category
        self.category = category
        self.details = merged
        self.code = code
        super().__init__(message)


class SolveForbidden(SolverDomainError):
    """Identity or role is not allowed to submit formal jobs."""


class IdentityClaimError(SolveForbidden):
    """Required identity claims are missing or empty."""


class RunNotFoundError(SolverDomainError):
    """Run does not exist or is outside the caller's tenant and session."""


@dataclass(frozen=True)
class EffectiveResources:
    cpus: float
    memory_mb: int
    walltime_seconds: int
    queue: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "walltime_seconds": self.walltime_seconds,
        }
        if self.queue is not None:
            result["queue"] = self.queue
        return result

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> EffectiveResources:
        queue = raw.get("queue")
        return cls(
            cpus=float(raw["cpus"]),
            memory_mb=int(raw["memory_mb"]),
            walltime_seconds=int(raw["walltime_seconds"]),
            queue=str(queue) if queue is not None else None,
        )


@dataclass(frozen=True)
class ValidatedRequest:
    code: str
    params: dict[str, Any]
    effective_resources: EffectiveResources
    timeout: int
    run_in_background: bool
    requested_resources: dict[str, Any] = field(default_factory=dict)

    def code_sha256(self) -> str:
        return hashlib.sha256(canonical_codec.encode(self.code).encode("utf-8")).hexdigest()

    def params_sha256(self) -> str:
        return hashlib.sha256(canonical_codec.encode(self.params).encode("utf-8")).hexdigest()

    def request_hash(self) -> str:
        payload = {
            "code": self.code,
            "params": self.params,
            "resources": self.effective_resources.as_dict(),
        }
        return hashlib.sha256(canonical_codec.encode(payload).encode("utf-8")).hexdigest()

    def to_job_spec(
        self,
        identity: SolveIdentity,
        *,
        job_id: str,
        operation_id: str,
        image_digest: str = "",
        environment_lock_hash: str = "",
        solver_backend: str = "worker_pool",
        result_kind: str = "solver",
    ) -> SolverJobSpec:
        return SolverJobSpec(
            job_id=job_id,
            run_id=job_id,
            code=self.code,
            params=dict(self.params),
            resources=self.effective_resources,
            image_digest=image_digest,
            environment_lock_hash=environment_lock_hash,
            queue=self.effective_resources.queue,
            tenant_id=identity.tenant_id,
            session_id=identity.session_id,
            user_id=identity.user_id,
            actor_kind=identity.actor_kind,
            actor_id=identity.actor_id,
            operation_id=operation_id,
            tool_call_id=identity.tool_call_id,
            request_hash=self.request_hash(),
            code_sha256=self.code_sha256(),
            params_sha256=self.params_sha256(),
            requested_resources=dict(self.requested_resources),
            detached=self.run_in_background,
            solver_backend=solver_backend,
            result_kind=result_kind,
        )


class ResourcePolicy:
    """Admission rules for script, params, timeout, walltime and pool capacity."""

    def __init__(
        self,
        max_walltime_seconds: int = 600,
        max_cpus: float = 2.0,
        max_memory_mb: int = 2048,
        default_walltime_seconds: int = 600,
        default_cpus: float = 1.0,
        default_memory_mb: int = 1024,
    ) -> None:
        self.max_walltime_seconds = max_walltime_seconds
        self.max_cpus = max_cpus
        self.max_memory_mb = max_memory_mb
        self.default_walltime_seconds = default_walltime_seconds
        self.default_cpus = default_cpus
        self.default_memory_mb = default_memory_mb

    def _finite_json(self, value: Any) -> None:
        if value is None:
            raise InvalidSolveInput(
                "模型参数值不能为 null 或非有限数值", "invalid_params"
            )
        if isinstance(value, (bool, int, str)):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise InvalidSolveInput(
                    "参数中包含非有限数值，正式求解参数必须为有限 JSON 值",
                    "invalid_params",
                )
            return
        if isinstance(value, list):
            for item in value:
                self._finite_json(item)
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise InvalidSolveInput("参数对象的键必须为字符串", "invalid_params")
                self._finite_json(item)
            return
        raise InvalidSolveInput("参数包含不受支持的 JSON 类型", "invalid_params")

    def validate_request(
        self,
        code: Any,
        params: Any,
        resources: Any,
        timeout: Any,
        run_in_background: Any,
    ) -> ValidatedRequest:
        if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE_LENGTH:
            raise InvalidSolveInput(
                "定稿脚本内容必须为非空字符串且不超过 100000 个字符",
                "invalid_code",
            )
        resolved_params = {} if params is None else params
        if not isinstance(resolved_params, dict):
            raise InvalidSolveInput("模型参数必须为 JSON 对象", "invalid_params")
        self._finite_json(resolved_params)
        try:
            canonical_codec.encode(resolved_params)
        except (TypeError, ValueError) as exc:
            raise InvalidSolveInput("模型参数无法序列化为有限 JSON", "invalid_params") from exc

        if isinstance(timeout, bool) or not isinstance(timeout, int):
            raise InvalidSolveInput("前台等待秒数必须为整数", "invalid_timeout")
        if not (MIN_TIMEOUT_SECONDS <= timeout <= MAX_TIMEOUT_SECONDS):
            raise InvalidSolveInput("前台等待秒数必须在 1 到 120 秒之间", "invalid_timeout")
        if not isinstance(run_in_background, bool):
            raise InvalidSolveInput("后台提交标记必须为布尔值", "invalid_input")

        effective = self._validate_resources(resources)
        return ValidatedRequest(
            code=code,
            params=resolved_params,
            effective_resources=effective,
            timeout=timeout,
            run_in_background=run_in_background,
            requested_resources=dict(resources) if isinstance(resources, dict) else {},
        )

    def _validate_resources(self, resources: Any) -> EffectiveResources:
        raw = {} if resources is None else resources
        if not isinstance(raw, dict):
            raise InvalidSolveInput("资源配置必须为对象", "invalid_resources")
        allowed_keys = {"cpus", "memory_mb", "walltime_seconds", "queue"}
        unknown = set(raw) - allowed_keys
        if unknown:
            raise InvalidSolveInput("资源配置包含不支持的字段", "invalid_resources")

        cpus_raw = raw.get("cpus")
        if cpus_raw is None:
            cpus = min(self.default_cpus, self.max_cpus)
        else:
            if isinstance(cpus_raw, bool) or not isinstance(cpus_raw, (int, float)):
                raise InvalidSolveInput("CPU 资源请求必须为正数", "invalid_resources")
            cpus = float(cpus_raw)
            if not math.isfinite(cpus) or cpus <= 0:
                raise InvalidSolveInput("CPU 资源请求必须为有限正数", "invalid_resources")
            if cpus > self.max_cpus:
                raise InvalidSolveInput(
                    "请求的 CPU 数量超过当前计算池单容器容量",
                    "resource_exceeds_pool_capacity",
                    details={"cpus": cpus, "max_cpus": self.max_cpus},
                )

        memory_raw = raw.get("memory_mb")
        if memory_raw is None:
            memory_mb = min(self.default_memory_mb, self.max_memory_mb)
        else:
            if isinstance(memory_raw, bool) or not isinstance(memory_raw, int) or memory_raw <= 0:
                raise InvalidSolveInput("内存资源请求必须为正整数（MB）", "invalid_resources")
            if memory_raw > self.max_memory_mb:
                raise InvalidSolveInput(
                    "请求的内存超过当前计算池单容器容量",
                    "resource_exceeds_pool_capacity",
                    details={"memory_mb": memory_raw, "max_memory_mb": self.max_memory_mb},
                )
            memory_mb = memory_raw

        walltime_raw = raw.get("walltime_seconds")
        if walltime_raw is None:
            walltime_seconds = min(
                self.default_walltime_seconds, self.max_walltime_seconds
            )
        else:
            if (
                isinstance(walltime_raw, bool)
                or not isinstance(walltime_raw, int)
                or walltime_raw <= 0
            ):
                raise InvalidSolveInput("硬墙钟秒数必须为正整数", "invalid_resources")
            if walltime_raw > self.max_walltime_seconds:
                raise InvalidSolveInput(
                    "请求的硬墙钟时间超过服务端允许上限",
                    "walltime_exceeds_limit",
                    details={
                        "walltime_seconds": walltime_raw,
                        "max_walltime_seconds": self.max_walltime_seconds,
                    },
                )
            walltime_seconds = walltime_raw

        queue_raw = raw.get("queue")
        if queue_raw is not None and (not isinstance(queue_raw, str) or not queue_raw.strip()):
            raise InvalidSolveInput("队列提示必须为非空字符串", "invalid_resources")
        return EffectiveResources(
            cpus=cpus,
            memory_mb=memory_mb,
            walltime_seconds=walltime_seconds,
            queue=queue_raw.strip() if isinstance(queue_raw, str) else None,
        )


class SolveIdentity:
    def __init__(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
        role: str,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        tool_call_id: str = "",
    ) -> None:
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.session_id = session_id
        self.role = role
        self.actor_kind = actor_kind
        self.actor_id = actor_id
        self.tool_call_id = tool_call_id

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any]) -> SolveIdentity:
        tenant_id = str(claims.get("tenant_id") or "").strip()
        user_id = str(claims.get("user_id") or "").strip()
        session_id = str(claims.get("session_id") or "").strip()
        if not tenant_id or not user_id or not session_id:
            raise IdentityClaimError("身份凭据缺少有效的租户、用户或任务标识")
        actor_kind = str(claims.get("actor_kind") or "main_assistant")
        if actor_kind not in VALID_ACTOR_KINDS:
            actor_kind = "main_assistant"
        actor_id = str(claims.get("actor_id") or "main")
        return cls(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            role=str(claims.get("role") or ""),
            actor_kind=actor_kind,
            actor_id=actor_id,
        )

    def authorize_solve(self) -> None:
        if self.role == "viewer":
            raise SolveForbidden("只读权限角色不能提交正式数值计算作业")

    def with_tool_call_id(self, tool_call_id: str) -> SolveIdentity:
        return SolveIdentity(
            self.tenant_id,
            self.user_id,
            self.session_id,
            self.role,
            self.actor_kind,
            self.actor_id,
            tool_call_id,
        )


@dataclass(frozen=True)
class SolverJobSpec:
    job_id: str
    run_id: str
    code: str
    params: dict[str, Any]
    resources: EffectiveResources
    image_digest: str
    environment_lock_hash: str
    queue: str | None = None
    tenant_id: str = ""
    session_id: str = ""
    user_id: str = ""
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    operation_id: str = ""
    tool_call_id: str = ""
    request_hash: str = ""
    code_sha256: str = ""
    params_sha256: str = ""
    requested_resources: dict[str, Any] = field(default_factory=dict)
    detached: bool = False
    solver_backend: str = "worker_pool"
    result_kind: str = "solver"




@dataclass(frozen=True)
class JobHandle:
    job_id: str
    run_id: str
    backend: str = "worker_pool"
    worker_id: str | None = None
    run_status: RunStatus = RunStatus.QUEUED


@dataclass(frozen=True)
class JobSnapshot:
    job_id: str
    run_id: str
    run_status: RunStatus
    exit_code: int | None = None
    result: Any = None
    metrics: dict[str, float] | None = None
    result_sha256: str | None = None
    result_truncated: bool = False
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_sha256: str = ""
    stderr_sha256: str = ""
    stdout_ref: str | None = None
    stderr_ref: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    error_kind: str | None = None
    error_message: str | None = None
    worker_id: str | None = None
    image_digest: str = ""
    environment_lock_hash: str = ""


DEFAULT_INLINE_RESULT_MAX_BYTES = 262144


@dataclass(frozen=True)
class StreamCapture:
    """Bounded stdout/stderr capture with full-stream hashes and storage refs."""

    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_sha256: str | None = None
    stderr_sha256: str | None = None
    stdout_ref: str | None = None
    stderr_ref: str | None = None

    @classmethod
    def from_snapshot(cls, snapshot: JobSnapshot) -> StreamCapture:
        return cls(
            stdout=snapshot.stdout,
            stderr=snapshot.stderr,
            stdout_truncated=snapshot.stdout_truncated,
            stderr_truncated=snapshot.stderr_truncated,
            stdout_sha256=snapshot.stdout_sha256,
            stderr_sha256=snapshot.stderr_sha256,
            stdout_ref=snapshot.stdout_ref,
            stderr_ref=snapshot.stderr_ref,
        )

    def evidence_fields(self) -> dict[str, Any]:
        return {
            "stdout": self.stdout,
            "stdout_truncated": self.stdout_truncated,
            "stdout_sha256": self.stdout_sha256,
            "stdout_ref": self.stdout_ref,
            "stderr": self.stderr,
            "stderr_truncated": self.stderr_truncated,
            "stderr_sha256": self.stderr_sha256,
            "stderr_ref": self.stderr_ref,
        }


@dataclass(frozen=True)
class RunOutcome:
    """Domain value object for terminal or observed run outcome facts."""

    exit_code: int | None = None
    error_kind: str | None = None
    error_message: str | None = None
    result: Any = None
    result_sha256: str | None = None
    result_truncated: bool = False
    metrics: dict[str, float] | None = None
    streams: StreamCapture = field(default_factory=StreamCapture)
    started_at: datetime | None = None
    duration_ms: int | None = None

    @classmethod
    def from_snapshot(cls, snapshot: JobSnapshot) -> RunOutcome:
        return cls(
            exit_code=snapshot.exit_code,
            error_kind=snapshot.error_kind,
            error_message=snapshot.error_message,
            result=snapshot.result,
            result_sha256=snapshot.result_sha256,
            result_truncated=snapshot.result_truncated,
            metrics=snapshot.metrics,
            streams=StreamCapture.from_snapshot(snapshot),
            started_at=snapshot.started_at,
            duration_ms=snapshot.duration_ms,
        )

    def metrics_for(self, run_status: RunStatus) -> dict[str, float] | None:
        return self.metrics if run_status == RunStatus.SUCCEEDED else None


@dataclass(frozen=True)
class RunLease:
    """Worker execution lease held by a non-terminal numerical run."""

    worker_id: str | None = None
    lease_id: str | None = None
    lease_expires_at: datetime | None = None
    heartbeat_at: datetime | None = None

    def is_active(self, now: datetime) -> bool:
        return self.lease_expires_at is not None and self.lease_expires_at > now

    def held_by(self, worker_id: str, lease_id: str) -> bool:
        return bool(lease_id) and self.lease_id == lease_id and self.worker_id == worker_id


@dataclass
class NumericalRun:
    """Rich domain model owning numerical run invariants and state transitions."""

    id: str
    operation_id: str
    tenant_id: str
    session_id: str
    user_id: str
    actor_kind: str
    actor_id: str
    tool_call_id: str
    code: str
    code_sha256: str
    params: dict[str, Any]
    params_sha256: str
    request_hash: str
    requested_resources: dict[str, Any]
    resources: EffectiveResources
    walltime_seconds: int
    run_status: RunStatus = RunStatus.QUEUED
    result_kind: str = "solver"
    detached: bool = False
    solver_backend: str = "worker_pool"
    lease: RunLease = field(default_factory=RunLease)
    outcome: RunOutcome = field(default_factory=RunOutcome)
    image_digest: str = ""
    environment_lock_hash: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    completion_event_id: str | None = None
    completion_delivered_at: datetime | None = None
    delivery_attempts: int = 0
    next_delivery_at: datetime | None = None
    last_delivery_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_job_spec(
        cls,
        spec: SolverJobSpec,
        now: datetime,
        backend_name: str = "worker_pool",
    ) -> NumericalRun:
        code_sha = spec.code_sha256 or hashlib.sha256(
            spec.code.encode("utf-8")
        ).hexdigest()
        params_sha = spec.params_sha256 or hashlib.sha256(
            canonical_codec.encode(spec.params).encode("utf-8")
        ).hexdigest()
        run_id = spec.run_id or str(uuid4())
        return cls(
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
            solver_backend=spec.solver_backend or backend_name,
            image_digest=spec.image_digest,
            environment_lock_hash=spec.environment_lock_hash,
            created_at=now,
            updated_at=now,
        )

    def is_terminal(self) -> bool:
        return self.run_status in TERMINAL_STATUSES

    def lease_active(self, now: datetime) -> bool:
        return not self.is_terminal() and self.lease.is_active(now)

    def ensure_request_matches(self, request_hash: str) -> None:
        if self.request_hash != request_hash:
            raise InvalidSolveInput(
                "相同 operation_id 已对应不同的代码、参数或资源配置",
                "idempotency_conflict",
                details={"operation_id": self.operation_id},
            )

    def mark_running(
        self,
        worker_id: str,
        lease_id: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> NumericalRun:
        if self.is_terminal():
            return self
        return replace(
            self,
            run_status=RunStatus.RUNNING,
            lease=RunLease(
                worker_id=worker_id,
                lease_id=lease_id,
                lease_expires_at=lease_expires_at,
                heartbeat_at=now,
            ),
            started_at=self.started_at or now,
            updated_at=now,
        )

    def detach(self, now: datetime | None = None) -> NumericalRun:
        if self.is_terminal() or self.detached:
            return self
        return replace(self, detached=True, updated_at=now or self.updated_at)

    def complete(
        self,
        run_status: RunStatus,
        outcome: RunOutcome,
        now: datetime,
    ) -> NumericalRun:
        if self.is_terminal():
            return self
        if run_status not in TERMINAL_STATUSES:
            raise ValueError("terminal transition requires a terminal status")
        effective_started = (
            outcome.started_at if outcome.started_at is not None else self.started_at
        )
        resolved_duration = outcome.duration_ms
        if resolved_duration is None and effective_started is not None:
            resolved_duration = max(0, int((now - effective_started).total_seconds() * 1000))
        resolved_result_sha = outcome.result_sha256
        if resolved_result_sha is None and outcome.result is not None:
            try:
                resolved_result_sha = hashlib.sha256(
                    canonical_codec.encode(outcome.result).encode("utf-8")
                ).hexdigest()
            except (TypeError, ValueError):
                resolved_result_sha = None
        resolved_delivery_id = self.completion_event_id
        next_delivery_at = self.next_delivery_at
        if self.detached and resolved_delivery_id is None:
            resolved_delivery_id = str(uuid4())
            next_delivery_at = now
        completed_outcome = replace(
            outcome,
            result_sha256=resolved_result_sha,
            metrics=outcome.metrics_for(run_status),
            started_at=effective_started,
            duration_ms=resolved_duration,
        )
        return replace(
            self,
            run_status=run_status,
            outcome=completed_outcome,
            lease=replace(self.lease, lease_expires_at=None),
            started_at=effective_started,
            finished_at=now,
            duration_ms=resolved_duration,
            completion_event_id=resolved_delivery_id,
            next_delivery_at=next_delivery_at,
            updated_at=now,
        )

    def mark_lost(
        self,
        now: datetime,
        error_kind: str = ERROR_WORKER_LOST,
        message: str = "求解工作进程失联或租约超时，本次运行已终止",
    ) -> NumericalRun:
        failed = self.complete(
            RunStatus.FAILED,
            RunOutcome(
                error_kind=error_kind,
                error_message=message,
                started_at=self.started_at,
            ),
            now,
        )
        return replace(failed, lease=replace(failed.lease, lease_id=None))

    def apply_snapshot(
        self, snapshot: JobSnapshot, now: datetime | None = None
    ) -> NumericalRun:
        if self.is_terminal():
            return self
        clock = now or datetime.now(UTC)
        if snapshot.run_status not in TERMINAL_STATUSES:
            next_status = snapshot.run_status
            if self.run_status == RunStatus.RUNNING and next_status == RunStatus.QUEUED:
                next_status = RunStatus.RUNNING
            return replace(
                self,
                run_status=next_status,
                lease=replace(
                    self.lease, worker_id=snapshot.worker_id or self.lease.worker_id
                ),
                started_at=self.started_at or snapshot.started_at,
                image_digest=snapshot.image_digest or self.image_digest,
                environment_lock_hash=snapshot.environment_lock_hash
                or self.environment_lock_hash,
                updated_at=snapshot.finished_at or clock,
            )
        finished_at = snapshot.finished_at or clock
        updated = self.complete(
            snapshot.run_status,
            RunOutcome.from_snapshot(snapshot),
            finished_at,
        )
        return replace(
            updated,
            lease=replace(
                updated.lease,
                worker_id=snapshot.worker_id or updated.lease.worker_id,
            ),
            image_digest=snapshot.image_digest or updated.image_digest,
            environment_lock_hash=snapshot.environment_lock_hash
            or updated.environment_lock_hash,
        )

    def to_job_spec(self) -> SolverJobSpec:
        return SolverJobSpec(
            job_id=self.id,
            run_id=self.id,
            code=self.code,
            params=self.params,
            resources=self.resources,
            image_digest=self.image_digest,
            environment_lock_hash=self.environment_lock_hash,
            queue=self.resources.queue,
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            user_id=self.user_id,
            actor_kind=self.actor_kind,
            actor_id=self.actor_id,
            operation_id=self.operation_id,
            tool_call_id=self.tool_call_id,
            request_hash=self.request_hash,
            code_sha256=self.code_sha256,
            params_sha256=self.params_sha256,
            requested_resources=self.requested_resources,
            detached=self.detached,
            solver_backend=self.solver_backend,
            result_kind=self.result_kind,
        )

    def to_job_snapshot(self) -> JobSnapshot:
        streams = self.outcome.streams
        return JobSnapshot(
            job_id=self.id,
            run_id=self.id,
            run_status=self.run_status,
            exit_code=self.outcome.exit_code,
            result=self.outcome.result,
            metrics=self.outcome.metrics,
            result_sha256=self.outcome.result_sha256,
            result_truncated=self.outcome.result_truncated,
            stdout=streams.stdout,
            stderr=streams.stderr,
            stdout_truncated=streams.stdout_truncated,
            stderr_truncated=streams.stderr_truncated,
            stdout_sha256=streams.stdout_sha256 or "",
            stderr_sha256=streams.stderr_sha256 or "",
            stdout_ref=streams.stdout_ref,
            stderr_ref=streams.stderr_ref,
            started_at=self.started_at,
            finished_at=self.finished_at,
            duration_ms=self.duration_ms,
            error_kind=self.outcome.error_kind,
            error_message=self.outcome.error_message,
            worker_id=self.lease.worker_id,
            image_digest=self.image_digest,
            environment_lock_hash=self.environment_lock_hash,
        )

    def pending_data(self) -> dict[str, Any]:
        return {
            "ok": True,
            "pending": True,
            "operation_id": self.operation_id,
            "run_id": self.id,
            "run_status": "running",
            "mcp_server": "numerics",
            "tool_name": "solve_model",
            "tool_call_id": self.tool_call_id,
        }

    def _base_data(self, tool_name: str) -> dict[str, Any]:
        return {
            "ok": True,
            "mcp_server": "numerics",
            "tool_name": tool_name,
            "result_kind": self.result_kind,
            "operation_id": self.operation_id,
            "run_id": self.id,
            "tool_call_id": self.tool_call_id,
            "run_status": self.run_status.value,
            "params": self.params,
            "params_sha256": self.params_sha256,
            "code_sha256": self.code_sha256,
            "resources": self.resources.as_dict(),
            "solver_backend": self.solver_backend,
            "image_digest": self.image_digest,
            "environment_lock_hash": self.environment_lock_hash,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "duration_ms": self.duration_ms,
        }

    def terminal_data(
        self,
        tool_name: str = "solve_model",
        inline_result_max_bytes: int = DEFAULT_INLINE_RESULT_MAX_BYTES,
    ) -> dict[str, Any]:
        data = self._base_data(tool_name)
        outcome = self.outcome
        result_value: Any = outcome.result
        truncated = bool(outcome.result_truncated)
        if result_value is not None and inline_result_max_bytes > 0:
            encoded = canonical_codec.encode(result_value).encode("utf-8")
            if len(encoded) > inline_result_max_bytes:
                result_value = None
                truncated = True
        result_sha = outcome.result_sha256
        if result_sha is None and outcome.result is not None:
            try:
                result_sha = hashlib.sha256(
                    canonical_codec.encode(outcome.result).encode("utf-8")
                ).hexdigest()
            except (TypeError, ValueError):
                result_sha = None
        data.update(
            {
                "exit_code": outcome.exit_code,
                "metrics": outcome.metrics_for(self.run_status),
                "result": result_value,
                "result_sha256": result_sha,
                "result_truncated": truncated,
                "error_kind": outcome.error_kind,
                "error_message": outcome.error_message,
                **outcome.streams.evidence_fields(),
                "worker_id": self.lease.worker_id,
            }
        )
        return data

    def view_data(
        self,
        tool_name: str = "get_run_result",
        now: datetime | None = None,
        inline_result_max_bytes: int = DEFAULT_INLINE_RESULT_MAX_BYTES,
    ) -> dict[str, Any]:
        if self.is_terminal():
            return self.terminal_data(tool_name, inline_result_max_bytes)
        data = self._base_data(tool_name)
        started = self.started_at or self.created_at
        clock = now or datetime.now(UTC)
        elapsed = max(0, int((clock - started).total_seconds() * 1000)) if started else None
        data.update(
            {
                "exit_code": None,
                "metrics": None,
                "result": None,
                "result_sha256": None,
                "result_truncated": False,
                "error_kind": None,
                "error_message": None,
                "stdout": "",
                "stdout_truncated": False,
                "stdout_sha256": None,
                "stdout_ref": None,
                "stderr": "",
                "stderr_truncated": False,
                "stderr_sha256": None,
                "stderr_ref": None,
                "worker_id": self.lease.worker_id,
                "duration_ms": elapsed,
            }
        )
        return data


@dataclass(frozen=True)
class CompletionEvent:
    event_id: str
    tenant_id: str
    user_id: str
    session_id: str
    actor_kind: str
    actor_id: str
    run_id: str
    operation_id: str
    tool_call_id: str
    event_type: str
    output: dict[str, Any] | None
    error: dict[str, Any] | None = None


class LeasePolicy:
    def __init__(self, lease_seconds: float = 30.0) -> None:
        self.lease_seconds = max(1.0, float(lease_seconds))

    def expiry(self, now: datetime) -> datetime:
        return now + timedelta(seconds=self.lease_seconds)

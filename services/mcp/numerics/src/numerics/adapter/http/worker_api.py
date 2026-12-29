from __future__ import annotations

import asyncio
import hmac
import logging
import math
import time
from datetime import datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from numerics.application.solving.model import (
    InvalidSolveInput,
    JobSnapshot,
    NumericalRun,
    RunStatus,
)
from numerics.application.solving.repository import RunRepository

logger = logging.getLogger(__name__)

TERMINAL_STATUS_VALUES = {
    RunStatus.SUCCEEDED.value,
    RunStatus.FAILED.value,
    RunStatus.TIMEOUT.value,
}


class WorkerSnapshotDecoder:
    """Validates worker-reported terminal snapshots before touching persistence."""

    def decode(self, raw: Any, run_id: str) -> JobSnapshot:
        if not isinstance(raw, dict):
            raise InvalidSolveInput("snapshot 必须为对象", "invalid_snapshot")
        status_value = raw.get("run_status")
        if status_value not in TERMINAL_STATUS_VALUES:
            raise InvalidSolveInput(
                "snapshot.run_status 必须为 succeeded/failed/timeout", "invalid_status"
            )
        metrics = self._metrics(raw.get("metrics"))
        result = raw.get("result")
        try:
            self._assert_finite_json(result)
        except ValueError as exc:
            raise InvalidSolveInput("result 包含非有限数值", "invalid_result") from exc
        return JobSnapshot(
            job_id=str(raw.get("job_id") or run_id),
            run_id=str(raw.get("run_id") or run_id),
            run_status=RunStatus(status_value),
            exit_code=self._optional_int(raw.get("exit_code")),
            result=result,
            metrics=metrics,
            result_sha256=self._optional_str(raw.get("result_sha256")),
            result_truncated=bool(raw.get("result_truncated", False)),
            stdout=str(raw.get("stdout") or "")[:65536],
            stderr=str(raw.get("stderr") or "")[:65536],
            stdout_truncated=bool(raw.get("stdout_truncated", False)),
            stderr_truncated=bool(raw.get("stderr_truncated", False)),
            stdout_sha256=str(raw.get("stdout_sha256") or ""),
            stderr_sha256=str(raw.get("stderr_sha256") or ""),
            stdout_ref=self._optional_str(raw.get("stdout_ref")),
            stderr_ref=self._optional_str(raw.get("stderr_ref")),
            started_at=self._optional_datetime(raw.get("started_at")),
            finished_at=self._optional_datetime(raw.get("finished_at")),
            duration_ms=self._optional_int(raw.get("duration_ms")),
            error_kind=self._optional_str(raw.get("error_kind")),
            error_message=self._optional_str(raw.get("error_message")),
            worker_id=self._optional_str(raw.get("worker_id")),
            image_digest=str(raw.get("image_digest") or ""),
            environment_lock_hash=str(raw.get("environment_lock_hash") or ""),
        )

    @staticmethod
    def _metrics(raw: Any) -> dict[str, float] | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise InvalidSolveInput("metrics 必须为对象", "invalid_metrics")
        decoded: dict[str, float] = {}
        for key, value in raw.items():
            if (
                not isinstance(key, str)
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise InvalidSolveInput(
                    "metrics 的值必须为有限数值", "invalid_metrics"
                )
            decoded[key] = float(value)
        return decoded

    @classmethod
    def _assert_finite_json(cls, value: Any) -> None:
        if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("non-finite float")
            return
        if isinstance(value, list):
            for item in value:
                cls._assert_finite_json(item)
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("non-string dict key")
                cls._assert_finite_json(item)
            return
        raise ValueError("unsupported JSON value")

    @staticmethod
    def _optional_str(value: Any) -> str | None:
        return str(value) if value is not None else None

    @staticmethod
    def _optional_int(value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidSolveInput("整数字段类型不正确", "invalid_snapshot")
        return value

    @staticmethod
    def _optional_datetime(value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidSolveInput("时间戳格式不合法", "invalid_snapshot") from exc


class WorkerCoordinationApi:
    """Internal worker claim/heartbeat/complete HTTP endpoints with shared token."""

    def __init__(
        self,
        repository: RunRepository,
        worker_token: str,
        lease_seconds: float = 30.0,
        long_poll_seconds: float = 5.0,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        self._repo = repository
        self._token = worker_token
        self._lease_seconds = lease_seconds
        self._long_poll_seconds = long_poll_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._decoder = WorkerSnapshotDecoder()

    def routes(self) -> list[Route]:
        return [
            Route("/internal/worker/claim", self.claim, methods=["POST"]),
            Route(
                "/internal/worker/heartbeat",
                self.heartbeat,
                methods=["POST"],
            ),
            Route(
                "/internal/worker/complete",
                self.complete,
                methods=["POST"],
            ),
        ]

    async def claim(self, request: Request) -> JSONResponse:
        if not self._authorized(request):
            return self._unauthorized()
        body = await self._body(request)
        if body is None:
            return self._bad_request("invalid_json")
        worker_id = body.get("worker_id")
        if not isinstance(worker_id, str) or not worker_id.strip():
            return self._bad_request("invalid_worker_id")
        lease_seconds = self._float_field(
            body.get("lease_seconds"), self._lease_seconds, 1.0, 3600.0
        )
        wait_seconds = self._float_field(
            body.get("wait_seconds"), self._long_poll_seconds, 0.0, 10.0
        )
        if lease_seconds is None or wait_seconds is None:
            return self._bad_request("invalid_lease_or_wait")

        deadline = time.monotonic() + wait_seconds
        while True:
            row = await self._repo.claim_next(
                worker_id.strip(), lease_seconds, datetime.now().astimezone()
            )
            if row is not None:
                return JSONResponse(
                    {"ok": True, "job": self._job_payload(row, lease_seconds)}
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return JSONResponse({"ok": True, "job": None})
            await asyncio.sleep(min(self._poll_interval_seconds, remaining))

    async def heartbeat(self, request: Request) -> JSONResponse:
        if not self._authorized(request):
            return self._unauthorized()
        body = await self._body(request)
        if body is None:
            return self._bad_request("invalid_json")
        run_id = body.get("run_id")
        lease_id = body.get("lease_id")
        worker_id = body.get("worker_id")
        if not all(
            isinstance(v, str) and v.strip()
            for v in (run_id, lease_id, worker_id)
        ):
            return self._bad_request("invalid_heartbeat_fields")
        lease_seconds = self._float_field(
            body.get("lease_seconds"), self._lease_seconds, 1.0, 3600.0
        )
        if lease_seconds is None:
            return self._bad_request("invalid_lease_seconds")
        expires = await self._repo.heartbeat(
            str(run_id).strip(),
            str(lease_id).strip(),
            str(worker_id).strip(),
            lease_seconds,
            datetime.now().astimezone(),
        )
        if expires is None:
            return JSONResponse(
                {"ok": False, "error": "lease_lost"}, status_code=409
            )
        return JSONResponse(
            {"ok": True, "lease_expires_at": expires.isoformat()}
        )

    async def complete(self, request: Request) -> JSONResponse:
        if not self._authorized(request):
            return self._unauthorized()
        body = await self._body(request)
        if body is None:
            return self._bad_request("invalid_json")
        run_id = body.get("run_id")
        lease_id = body.get("lease_id")
        worker_id = body.get("worker_id")
        if not all(
            isinstance(v, str) and v.strip()
            for v in (run_id, lease_id, worker_id)
        ):
            return self._bad_request("invalid_complete_fields")
        try:
            snapshot = self._decoder.decode(body.get("snapshot"), str(run_id).strip())
        except InvalidSolveInput as exc:
            return self._bad_request(exc.category)
        row, outcome = await self._repo.complete_from_worker(
            str(run_id).strip(),
            str(lease_id).strip(),
            str(worker_id).strip(),
            snapshot,
            datetime.now().astimezone(),
        )
        if outcome in ("applied", "already_terminal"):
            return JSONResponse(
                {
                    "ok": True,
                    "outcome": outcome,
                    "run_status": row.run_status.value if row else None,
                }
            )
        if outcome == "lease_lost":
            return JSONResponse(
                {"ok": False, "error": "lease_lost"}, status_code=409
            )
        if outcome == "not_found":
            return JSONResponse(
                {"ok": False, "error": "not_found"}, status_code=404
            )
        return self._bad_request(outcome)

    def _authorized(self, request: Request) -> bool:
        if not self._token:
            return False
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        supplied = header.removeprefix("Bearer ").strip()
        if not supplied:
            return False
        return hmac.compare_digest(
            supplied.encode("utf-8"), self._token.encode("utf-8")
        )

    @staticmethod
    async def _body(request: Request) -> dict[str, Any] | None:
        try:
            parsed = await request.json()
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _float_field(
        raw: Any, default: float, minimum: float, maximum: float
    ) -> float | None:
        if raw is None:
            return default
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        value = float(raw)
        if not math.isfinite(value):
            return None
        return min(max(value, minimum), maximum)

    @staticmethod
    def _job_payload(row: NumericalRun, lease_seconds: float) -> dict[str, Any]:
        return {
            "job_id": row.id,
            "run_id": row.id,
            "lease_id": row.lease.lease_id,
            "lease_expires_at": (
                row.lease.lease_expires_at.isoformat() if row.lease.lease_expires_at else None
            ),
            "lease_seconds": lease_seconds,
            "code": row.code,
            "params": row.params,
            "resources": row.resources.as_dict(),
            "walltime_seconds": row.walltime_seconds,
            "image_digest": row.image_digest,
            "environment_lock_hash": row.environment_lock_hash,
            "solver_backend": row.solver_backend,
            "result_kind": row.result_kind,
            "operation_id": row.operation_id,
        }

    @staticmethod
    def _unauthorized() -> JSONResponse:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    @staticmethod
    def _bad_request(reason: str) -> JSONResponse:
        return JSONResponse(
            {"ok": False, "error": reason}, status_code=400
        )

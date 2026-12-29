from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any, Protocol

import httpx

from numerics.application.solving.model import (
    EffectiveResources,
    JobSnapshot,
    SolverJobSpec,
)

logger = logging.getLogger(__name__)


class JobExecutor(Protocol):
    async def execute(self, spec: SolverJobSpec) -> JobSnapshot:
        ...


class WorkerAgent:
    """Pulls jobs from numerics internal API, executes them and reports back."""

    def __init__(
        self,
        numerics_url: str,
        worker_token: str,
        worker_id: str,
        executor: JobExecutor,
        lease_seconds: float = 30.0,
        long_poll_seconds: float = 5.0,
        retry_interval_seconds: float = 0.5,
    ) -> None:
        self._numerics_url = numerics_url
        self._token = worker_token
        self._worker_id = worker_id
        self._executor = executor
        self._lease_seconds = lease_seconds
        self._long_poll_seconds = long_poll_seconds
        self._retry_interval_seconds = retry_interval_seconds

    async def run_once(self, client: httpx.AsyncClient) -> bool:
        claim = await client.post(
            "/internal/worker/claim",
            json={
                "worker_id": self._worker_id,
                "lease_seconds": self._lease_seconds,
                "wait_seconds": self._long_poll_seconds,
            },
        )
        claim.raise_for_status()
        job = claim.json().get("job")
        if not isinstance(job, dict):
            return False

        spec = self._spec_from_job(job)
        stop_heartbeat = asyncio.Event()
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(client, job, stop_heartbeat)
        )
        try:
            snapshot = await self._executor.execute(spec)
        finally:
            stop_heartbeat.set()
            await asyncio.gather(heartbeat_task, return_exceptions=True)

        complete = await client.post(
            "/internal/worker/complete",
            json={
                "run_id": str(job["run_id"]),
                "lease_id": str(job["lease_id"]),
                "worker_id": self._worker_id,
                "snapshot": self._snapshot_payload(snapshot),
            },
        )
        if complete.status_code in (404, 409):
            logger.info(
                "worker completion ignored (lease lost or run gone) run_id=%s status=%s",
                job.get("run_id"),
                complete.status_code,
            )
            return True
        complete.raise_for_status()
        return True

    async def run_forever(
        self, client: httpx.AsyncClient, stop: asyncio.Event
    ) -> None:
        while not stop.is_set():
            try:
                await self.run_once(client)
            except asyncio.CancelledError:
                raise
            except httpx.HTTPError as exc:
                logger.warning("worker HTTP coordination error: %s", type(exc).__name__)
                await self._sleep_or_stop(stop, self._retry_interval_seconds)
            except Exception:
                logger.exception("worker agent iteration failed")
                await self._sleep_or_stop(stop, self._retry_interval_seconds)

    async def _heartbeat_loop(
        self, client: httpx.AsyncClient, job: dict[str, Any], stop: asyncio.Event
    ) -> None:
        interval = max(0.2, self._lease_seconds / 3.0)
        while not stop.is_set():
            await self._sleep_or_stop(stop, interval)
            if stop.is_set():
                return
            try:
                resp = await client.post(
                    "/internal/worker/heartbeat",
                    json={
                        "run_id": str(job["run_id"]),
                        "lease_id": str(job["lease_id"]),
                        "worker_id": self._worker_id,
                        "lease_seconds": self._lease_seconds,
                    },
                )
                if resp.status_code == 409:
                    logger.info("worker heartbeat lease lost run_id=%s", job.get("run_id"))
                    return
            except httpx.HTTPError:
                continue

    @staticmethod
    async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=max(0.01, seconds))

    @staticmethod
    def _spec_from_job(job: dict[str, Any]) -> SolverJobSpec:
        resources = EffectiveResources.from_mapping(job.get("resources") or {})
        return SolverJobSpec(
            job_id=str(job.get("job_id") or job["run_id"]),
            run_id=str(job["run_id"]),
            code=str(job["code"]),
            params=dict(job.get("params") or {}),
            resources=resources,
            image_digest=str(job.get("image_digest") or ""),
            environment_lock_hash=str(job.get("environment_lock_hash") or ""),
            queue=resources.queue,
            operation_id=str(job.get("operation_id") or ""),
            solver_backend=str(job.get("solver_backend") or "worker_pool"),
            result_kind=str(job.get("result_kind") or "solver"),
        )

    @staticmethod
    def _snapshot_payload(snapshot: JobSnapshot) -> dict[str, Any]:
        return {
            "job_id": snapshot.job_id,
            "run_id": snapshot.run_id,
            "run_status": snapshot.run_status.value,
            "exit_code": snapshot.exit_code,
            "result": snapshot.result,
            "metrics": snapshot.metrics,
            "result_sha256": snapshot.result_sha256,
            "result_truncated": snapshot.result_truncated,
            "stdout": snapshot.stdout,
            "stderr": snapshot.stderr,
            "stdout_truncated": snapshot.stdout_truncated,
            "stderr_truncated": snapshot.stderr_truncated,
            "stdout_sha256": snapshot.stdout_sha256,
            "stderr_sha256": snapshot.stderr_sha256,
            "stdout_ref": snapshot.stdout_ref,
            "stderr_ref": snapshot.stderr_ref,
            "started_at": (
                snapshot.started_at.isoformat() if snapshot.started_at else None
            ),
            "finished_at": (
                snapshot.finished_at.isoformat() if snapshot.finished_at else None
            ),
            "duration_ms": snapshot.duration_ms,
            "error_kind": snapshot.error_kind,
            "error_message": snapshot.error_message,
            "worker_id": snapshot.worker_id,
            "image_digest": snapshot.image_digest,
            "environment_lock_hash": snapshot.environment_lock_hash,
        }

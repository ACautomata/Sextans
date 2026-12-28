from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from uuid import uuid4

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from numerics.workerexec.agent import WorkerAgent
from numerics.workerexec.runner import SubprocessJobExecutor


@dataclass(frozen=True)
class WorkerRuntimeConfig:
    numerics_url: str
    worker_token: str
    scratch_root: str
    lease_seconds: float
    long_poll_seconds: float
    result_max_bytes: int
    image_digest: str
    environment_lock_hash: str
    worker_id: str


class WorkerRuntimeConfigLoader:
    """Reads worker-only environment without requiring JWT or DB settings."""

    def load(self, environ: Mapping[str, str] | None = None) -> WorkerRuntimeConfig:
        env = os.environ if environ is None else environ
        return WorkerRuntimeConfig(
            numerics_url=env.get("NUMERICS_INTERNAL_URL", "http://numerics:8014"),
            worker_token=env.get("SOLVER_WORKER_TOKEN", ""),
            scratch_root=env.get("SOLVER_SCRATCH_ROOT", "/scratch"),
            lease_seconds=float(env.get("SOLVER_LEASE_SECONDS", "30")),
            long_poll_seconds=float(env.get("SOLVER_LONG_POLL_SECONDS", "5")),
            result_max_bytes=int(env.get("SOLVER_RESULT_MAX_BYTES", "1048576")),
            image_digest=env.get("SOLVER_IMAGE_DIGEST", ""),
            environment_lock_hash=env.get("SOLVER_ENVIRONMENT_LOCK_HASH", ""),
            worker_id=(
                f"{socket.gethostname()}-{os.getpid()}-{uuid4().hex[:8]}"
            ),
        )


worker_config_loader = WorkerRuntimeConfigLoader()


class WorkerHealthApplication:
    """Health server for solver-worker; runs job loop only when worker token is set."""

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        agent: WorkerAgent | None = None,
    ) -> None:
        self._config = worker_config_loader.load(environ)
        self._agent = agent
        self.app = Starlette(
            routes=[Route("/healthz", self.healthz, methods=["GET"])],
            lifespan=self.lifespan,
        )

    @asynccontextmanager
    async def lifespan(self, app: Starlette) -> AsyncIterator[None]:
        token = self._config.worker_token
        if not token and self._agent is None:
            yield
            return
        config = self._config
        agent = self._agent or WorkerAgent(
            numerics_url=config.numerics_url,
            worker_token=token,
            worker_id=config.worker_id,
            executor=SubprocessJobExecutor(
                scratch_root=config.scratch_root,
                result_max_bytes=config.result_max_bytes,
                image_digest=config.image_digest,
                environment_lock_hash=config.environment_lock_hash,
            ),
            lease_seconds=config.lease_seconds,
            long_poll_seconds=config.long_poll_seconds,
        )
        timeout = httpx.Timeout(config.long_poll_seconds + 30.0, connect=10.0)
        async with httpx.AsyncClient(
            base_url=config.numerics_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        ) as client:
            stop = asyncio.Event()
            task = asyncio.create_task(agent.run_forever(client, stop))
            try:
                yield
            finally:
                stop.set()
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})


app = WorkerHealthApplication().app

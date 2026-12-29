from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime

from sextans.common import LoggingSetup, RequestIdMiddleware, ServiceMetrics
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from numerics.adapter.db.postgres import PostgresRunRepository
from numerics.adapter.http.events import ControlPlaneEventPublisher
from numerics.adapter.http.worker_api import WorkerCoordinationApi
from numerics.adapter.solver.pool import WorkerPoolSolverBackend
from numerics.application.solving.model import ResourcePolicy
from numerics.application.solving.repository import RunRepository
from numerics.application.solving.use_case import (
    DeliveryCoordinator,
    DeliveryPolicy,
    GetRunResultUseCase,
    SolveModelUseCase,
    SolveRunOptions,
)
from numerics.config import Settings
from numerics.server import NumericsMcpServer, NumericsToolbox

LoggingSetup.configure_from_env("numerics")
logger = logging.getLogger(__name__)


class NumericsApplication:
    """Composition root for numerics MCP app, internal worker API and maintenance."""

    def __init__(
        self,
        settings: Settings,
        toolbox: NumericsToolbox | None = None,
        repository: RunRepository | None = None,
    ) -> None:
        if settings.solver_backend != "worker_pool":
            raise ValueError(f"不支持的 SOLVER_BACKEND：{settings.solver_backend}")
        self._settings = settings
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "numerics"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        self._owns_repository = repository is None
        resolved_repo: RunRepository | None = repository
        if toolbox is None or repository is not None:
            if resolved_repo is None:
                resolved_repo = PostgresRunRepository(
                    settings.conninfo(), min_size=0
                )
            if toolbox is None:
                toolbox = self._build_toolbox(
                    settings, resolved_repo
                )
        self._repository = resolved_repo
        self._mcp = NumericsMcpServer(settings, toolbox=toolbox).build()
        self._mcp_app = self._mcp.http_app(path="/mcp")
        routes: list[Route | Mount] = [
            Route("/healthz", self.healthz, methods=["GET"]),
            Route("/readyz", self.readyz, methods=["GET"]),
            Route("/metrics", self.metrics, methods=["GET"]),
        ]
        if resolved_repo is not None:
            worker_api = WorkerCoordinationApi(
                resolved_repo,
                settings.solver_worker_token,
                lease_seconds=settings.solver_lease_seconds,
                long_poll_seconds=settings.solver_long_poll_seconds,
            )
            routes.extend(worker_api.routes())
        routes.append(Mount("/", app=self._mcp_app))
        self.app = Starlette(
            routes=routes,
            middleware=[Middleware(RequestIdMiddleware, metrics=self._metrics)],
            lifespan=self.lifespan,
        )

    @staticmethod
    def _build_toolbox(
        settings: Settings,
        repository: RunRepository,
    ) -> NumericsToolbox:
        backend = WorkerPoolSolverBackend(
            repository, backend_name="worker_pool"
        )
        policy = ResourcePolicy(
            max_walltime_seconds=settings.solver_max_walltime_seconds,
            max_cpus=settings.solver_pool_cpus,
            max_memory_mb=settings.solver_pool_memory_mb,
            default_walltime_seconds=settings.solver_default_walltime_seconds,
            default_cpus=settings.solver_default_cpus,
            default_memory_mb=settings.solver_default_memory_mb,
        )
        options = SolveRunOptions(
            poll_interval_seconds=0.1,
            image_digest=settings.solver_image_digest,
            environment_lock_hash=settings.solver_environment_lock_hash,
            solver_backend=settings.solver_backend,
            inline_result_max_bytes=settings.solver_inline_result_max_bytes,
        )
        solve = SolveModelUseCase(repository, backend, policy, options)
        get_result = GetRunResultUseCase(
            repository, settings.solver_inline_result_max_bytes
        )
        return NumericsToolbox(solve, get_result)

    @asynccontextmanager
    async def lifespan(self, app: Starlette) -> AsyncIterator[None]:
        repo = self._repository
        maintenance_enabled = repo is not None
        if isinstance(repo, PostgresRunRepository):
            try:
                await repo.open()
            except Exception:
                logger.warning("numerics database pool not ready at startup")
        stop = asyncio.Event()
        tasks: list[asyncio.Task[None]] = []
        if maintenance_enabled and repo is not None:
            publisher = ControlPlaneEventPublisher(
                self._settings.control_plane_internal_url,
                self._settings.internal_jwt_secret,
            )
            delivery = DeliveryCoordinator(
                repo,
                publisher,
                policy=DeliveryPolicy(
                    base_backoff_seconds=self._settings.solver_delivery_base_backoff_seconds,
                    max_backoff_seconds=self._settings.solver_delivery_max_backoff_seconds,
                ),
                inline_result_max_bytes=self._settings.solver_inline_result_max_bytes,
            )
            tasks.append(asyncio.create_task(self._reaper_loop(repo, stop)))
            tasks.append(asyncio.create_task(self._delivery_loop(delivery, stop)))
        try:
            async with self._mcp_app.lifespan(self._mcp_app):
                yield
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
            if isinstance(repo, PostgresRunRepository) and self._owns_repository:
                await repo.close()

    async def _reaper_loop(self, repo: RunRepository, stop: asyncio.Event) -> None:
        interval = max(0.1, self._settings.solver_reconcile_interval_seconds)
        while not stop.is_set():
            try:
                reaped = await repo.reconcile_leases(datetime.now(UTC))
                if reaped:
                    logger.info("reconciled %s expired numerical leases", len(reaped))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("lease reconciliation pass failed")
            await self._sleep_interval(stop, interval)

    async def _delivery_loop(
        self, delivery: DeliveryCoordinator, stop: asyncio.Event
    ) -> None:
        interval = max(0.05, self._settings.solver_delivery_interval_seconds)
        while not stop.is_set():
            try:
                await delivery.dispatch_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("completion delivery pass failed")
            await self._sleep_interval(stop, interval)

    @staticmethod
    async def _sleep_interval(stop: asyncio.Event, seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=seconds)

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)


app = NumericsApplication(Settings.from_env()).app

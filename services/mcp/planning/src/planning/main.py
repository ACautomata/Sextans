from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans.common import LoggingSetup, RequestIdMiddleware, ServiceMetrics
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from planning.adapter.db.report_store import PostgresReportRepository
from planning.adapter.db.run_log import PostgresRunLogRepository
from planning.application.reporting.model import (
    PlanVerificationPolicy,
    ReportPayloadPrecheck,
    ReportPublicationBuilder,
)
from planning.application.reporting.use_case import (
    GetValidationReport,
    SearchExperimentPlanningReports,
    SubmitExperimentPlanningReport,
    ValidateExperimentPlanningReport,
)
from planning.config import Settings
from planning.server import PlanningMcpServer, PlanningToolbox

LoggingSetup.configure_from_env("planning")


class PlanningApplication:
    def __init__(self, settings: Settings, toolbox: PlanningToolbox | None = None) -> None:
        self._settings = settings
        self._pool: AsyncConnectionPool | None = None
        self._run_pool: AsyncConnectionPool | None = None
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "planning"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        resolved = toolbox if toolbox is not None else self._build_toolbox(settings)
        self._mcp = PlanningMcpServer(settings, resolved).build()
        self._mcp_app = self._mcp.http_app(path="/mcp")
        self.app = Starlette(
            routes=[
                Route("/healthz", self.healthz, methods=["GET"]),
                Route("/readyz", self.readyz, methods=["GET"]),
                Route("/metrics", self.metrics, methods=["GET"]),
                Mount("/", app=self._mcp_app),
            ],
            middleware=[Middleware(RequestIdMiddleware, metrics=self._metrics)],
            lifespan=self.lifespan,
        )

    def _build_toolbox(self, settings: Settings) -> PlanningToolbox:
        pool = AsyncConnectionPool(
            conninfo=settings.conninfo(),
            open=False,
            min_size=0,
            max_size=32,
            kwargs={"row_factory": dict_row},
        )
        run_pool = AsyncConnectionPool(
            conninfo=settings.conninfo(),
            open=False,
            min_size=0,
            max_size=16,
            kwargs={"row_factory": dict_row},
        )
        self._pool = pool
        self._run_pool = run_pool
        runs = PostgresRunLogRepository(run_pool)
        reports = PostgresReportRepository(pool)
        policy = PlanVerificationPolicy()
        precheck = ReportPayloadPrecheck()
        builder = ReportPublicationBuilder()
        return PlanningToolbox(
            submit=SubmitExperimentPlanningReport(runs, reports, policy, precheck, builder),
            validate=ValidateExperimentPlanningReport(runs, reports, policy, precheck, builder),
            search=SearchExperimentPlanningReports(reports),
            get_report=GetValidationReport(reports),
        )

    @asynccontextmanager
    async def lifespan(self, app: Starlette) -> AsyncIterator[None]:
        if self._pool is not None:
            await self._pool.open()
        if self._run_pool is not None:
            await self._run_pool.open()
        try:
            async with self._mcp_app.lifespan(self._mcp_app):
                yield
        finally:
            if self._run_pool is not None:
                await self._run_pool.close()
            if self._pool is not None:
                await self._pool.close()

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)


app = PlanningApplication(Settings.from_env()).app

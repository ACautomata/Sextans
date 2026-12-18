from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans_common import Uuid7
from sextans_contracts import RunAccepted, RuntimeRunRequest
from sextans_llm_provider import LLMProvider, ModelPurpose

from runtime_app.auth import internal_token_verifier
from runtime_app.config import Settings
from runtime_app.events import RedisEventWriter
from runtime_app.graph import ReActGraph
from runtime_app.llm import LangChainChatModel
from runtime_app.runner import RunOrchestrator

logger = logging.getLogger(__name__)


class RuntimeApplication:
    """Owns the agent runtime's resources, routes, and request lifecycle."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or Settings.from_env()
        self._pool: AsyncConnectionPool | None = None
        self._events: RedisEventWriter | None = None
        self._orchestrator: RunOrchestrator | None = None
        self._llm_provider: LLMProvider | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.app = FastAPI(title="Sextans Agent Runtime", lifespan=self.lifespan)
        self.app.middleware("http")(self.request_id_middleware)
        self.app.add_api_route("/healthz", self.healthz, methods=["GET"])
        self.app.add_api_route("/readyz", self.readyz, methods=["GET"])
        self.app.add_api_route(
            "/internal/sessions/{session_id}/runs",
            self.start_run,
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
            response_model=RunAccepted,
        )

    def _ensure_llm_provider(self) -> LLMProvider:
        if self._llm_provider is None:
            self._llm_provider = LLMProvider.from_settings(self._settings.llm)
        return self._llm_provider

    async def validate_llm_startup(self) -> None:
        provider = self._ensure_llm_provider()
        await provider.validate_startup()

    async def aclose_llm(self) -> None:
        provider = self._llm_provider
        self._llm_provider = None
        if provider is not None:
            await provider.aclose()

    @asynccontextmanager
    async def lifespan(self, app: FastAPI):
        provider = self._ensure_llm_provider()
        try:
            await provider.validate_startup()
            conninfo = self._settings.conninfo("runtime_checkpoint")
            async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
                await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
            pool = AsyncConnectionPool(
                conninfo=conninfo,
                open=False,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
            )
            await pool.open()
            checkpointer = AsyncPostgresSaver(pool)
            await checkpointer.setup()
            llm = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            graph = ReActGraph(llm, checkpointer=checkpointer).compile()
            events = RedisEventWriter(self._settings.redis_url)
        except Exception:
            await self.aclose_llm()
            raise
        self._pool = pool
        self._events = events
        self._orchestrator = RunOrchestrator(graph, events)
        try:
            yield
        finally:
            for task in list(self._tasks):
                task.cancel()
            await events.close()
            await pool.close()
            self._pool = None
            self._events = None
            self._orchestrator = None
            await self.aclose_llm()

    async def request_id_middleware(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    async def healthz(self) -> dict[str, str]:
        return {"status": "ok"}

    async def readyz(self) -> JSONResponse:
        checks: dict[str, str] = {}
        try:
            if self._pool is None:
                raise RuntimeError("pool not initialized")
            async with self._pool.connection() as conn:
                await conn.execute("SELECT 1")
            checks["postgres"] = "ok"
        except Exception:
            checks["postgres"] = "error"
        try:
            checks["redis"] = (
                "ok" if self._events is not None and await self._events.ping() else "error"
            )
        except Exception:
            checks["redis"] = "error"
        try:
            provider = self._ensure_llm_provider()
            connectivity = await provider.check_connectivity()
        except Exception:
            checks["llm"] = "error"
            checks["embedding"] = "error"
        else:
            chat_ok = all(
                check.ok for check in connectivity if check.purpose is not ModelPurpose.EMBEDDING
            )
            embedding_ok = all(
                check.ok for check in connectivity if check.purpose is ModelPurpose.EMBEDDING
            )
            checks["llm"] = "ok" if chat_ok else "error"
            checks["embedding"] = "ok" if embedding_ok else "error"
        healthy = all(v == "ok" for v in checks.values())
        return JSONResponse(
            {"status": "ok" if healthy else "degraded", "checks": checks},
            status_code=200 if healthy else 503,
        )

    async def start_run(
        self,
        session_id: str,
        payload: RuntimeRunRequest,
        claims: Annotated[dict[str, Any], Depends(internal_token_verifier)],
    ) -> RunAccepted:
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        if self._orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        run_id = str(Uuid7.new())
        task = asyncio.create_task(self._orchestrator.run(payload, run_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return RunAccepted(run_id=run_id)


app = RuntimeApplication().app

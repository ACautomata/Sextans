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

from runtime_app.auth import internal_token_verifier
from runtime_app.config import Settings
from runtime_app.events import RedisEventWriter
from runtime_app.graph import build_react_graph
from runtime_app.llm import ScriptedChatModel
from runtime_app.runner import RunOrchestrator

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    conninfo = settings.conninfo("runtime_checkpoint")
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
    llm = ScriptedChatModel(delay_seconds=settings.fake_llm_delay_seconds)
    graph = build_react_graph(llm, checkpointer=checkpointer)
    events = RedisEventWriter(settings.redis_url)
    app.state.settings = settings
    app.state.pool = pool
    app.state.events = events
    app.state.orchestrator = RunOrchestrator(graph, events)
    app.state.tasks = set()
    try:
        yield
    finally:
        for task in list(app.state.tasks):
            task.cancel()
        await events.close()
        await pool.close()


app = FastAPI(title="Sextans Agent Runtime", lifespan=lifespan)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        async with request.app.state.pool.connection() as conn:
            await conn.execute("SELECT 1")
        checks["postgres"] = "ok"
    except Exception:
        checks["postgres"] = "error"
    try:
        checks["redis"] = "ok" if await request.app.state.events.ping() else "error"
    except Exception:
        checks["redis"] = "error"
    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ok" if healthy else "degraded", "checks": checks},
        status_code=200 if healthy else 503,
    )


@app.post(
    "/internal/sessions/{session_id}/runs",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=RunAccepted,
)
async def start_run(
    session_id: str,
    payload: RuntimeRunRequest,
    request: Request,
    claims: Annotated[dict[str, Any], Depends(internal_token_verifier)],
) -> RunAccepted:
    if str(payload.session_id) != session_id:
        raise HTTPException(status_code=400, detail="session_id mismatch")
    if claims.get("tenant_id") != str(payload.tenant_id):
        raise HTTPException(status_code=403, detail="tenant mismatch")
    run_id = str(Uuid7.new())
    task = asyncio.create_task(request.app.state.orchestrator.run(payload, run_id))
    request.app.state.tasks.add(task)
    task.add_done_callback(request.app.state.tasks.discard)
    return RunAccepted(run_id=run_id)

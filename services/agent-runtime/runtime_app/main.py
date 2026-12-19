from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans_common import HandoffEventStream, LogContext, LoggingSetup, Uuid7
from sextans_contracts import (
    HandoffDraft,
    HandoffDraftRequest,
    RunAccepted,
    RunCancelled,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)
from sextans_llm_provider import LLMProvider, ModelPurpose

from runtime_app.auth import (
    cancel_token_verifier,
    handoff_token_verifier,
    internal_token_verifier,
    resume_token_verifier,
)
from runtime_app.config import Settings
from runtime_app.demo import DemoScript
from runtime_app.events import RedisEventWriter
from runtime_app.gate.idempotency import InMemoryIdempotencyStore
from runtime_app.gate.model import InterruptNotPending
from runtime_app.graph import ReActGraph
from runtime_app.handoff.consumer import HandoffConsumer, RuntimeHandoffInitializer
from runtime_app.handoff.draft import (
    HandoffDraftError,
    HandoffDraftGraph,
    HandoffDraftRunner,
    HandoffDraftUnavailable,
)
from runtime_app.llm import LangChainChatModel, ScriptedToolModel
from runtime_app.mcp import McpServerConfig, McpToolClient, McpToolRegistry
from runtime_app.metrics import RuntimeMetrics
from runtime_app.review.classifier import LlmReviewClassifier, ScriptedReviewClassifier
from runtime_app.review.policy import ReviewPolicy
from runtime_app.review.rules import DeterministicReviewRules
from runtime_app.runner import RunOrchestrator
from runtime_app.runs import RunRegistry
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)
LoggingSetup.configure_from_env("agent-runtime")


class RuntimeApplication:
    """Owns the agent runtime's resources, routes, and request lifecycle."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or Settings.from_env()
        self._pool: AsyncConnectionPool | None = None
        self._events: RedisEventWriter | None = None
        self._orchestrator: RunOrchestrator | None = None
        self._llm_provider: LLMProvider | None = None
        self._handoff_runner: HandoffDraftRunner | None = None
        self._handoff_consumer: HandoffConsumer | None = None
        self._handoff_task: asyncio.Task[None] | None = None
        self._runs = RunRegistry()
        self._tasks = self._runs.tasks
        self.app = FastAPI(title="Sextans Agent Runtime", lifespan=self.lifespan)
        self.app.middleware("http")(self.request_id_middleware)
        self.app.add_api_route("/healthz", self.healthz, methods=["GET"])
        self.app.add_api_route("/readyz", self.readyz, methods=["GET"])
        self.app.add_api_route("/metrics", self.metrics, methods=["GET"])
        self.app.add_api_route(
            "/internal/sessions/{session_id}/runs",
            self.start_run,
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
            response_model=RunAccepted,
        )
        self.app.add_api_route(
            "/internal/sessions/{session_id}/resumes",
            self.resume_run,
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
            response_model=RunAccepted,
        )
        self.app.add_api_route(
            "/internal/sessions/{session_id}/cancel",
            self.cancel_run,
            methods=["POST"],
            response_model=RunCancelled,
        )
        self.app.add_api_route(
            "/internal/sessions/{session_id}/handoff-draft",
            self.draft_handoff,
            methods=["POST"],
            response_model=HandoffDraft,
        )

    def _build_llm_and_classifier(self) -> tuple[Any, Any]:
        turns = DemoScript.turns_for(self._settings.fake_llm_script)
        if turns is not None:
            return ScriptedToolModel(turns=turns), ScriptedReviewClassifier()
        provider = self._ensure_llm_provider()
        llm = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
        classifier = (
            LlmReviewClassifier(
                LangChainChatModel(provider.chat_model(ModelPurpose.AUTO_REVIEW))
            )
            if self._settings.review_classifier_enabled
            else None
        )
        return llm, classifier

    def build_mcp_registry(self, catalog: ToolCatalog) -> McpToolRegistry:
        clients: list[McpToolClient] = []
        if self._settings.mcp_compound_url:
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        name="compound",
                        url=self._settings.mcp_compound_url,
                        scope=self._settings.mcp_compound_scope,
                        timeout_seconds=self._settings.mcp_timeout_seconds,
                        max_retries=self._settings.mcp_max_retries,
                        retry_backoff_seconds=self._settings.mcp_retry_backoff_seconds,
                    ),
                    self._settings.internal_jwt_secret,
                )
            )
        if self._settings.mcp_properties_url:
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        name="properties",
                        url=self._settings.mcp_properties_url,
                        scope=self._settings.mcp_properties_scope,
                        timeout_seconds=self._settings.mcp_properties_timeout_seconds,
                        max_retries=self._settings.mcp_max_retries,
                        retry_backoff_seconds=self._settings.mcp_retry_backoff_seconds,
                    ),
                    self._settings.internal_jwt_secret,
                )
            )
        if self._settings.mcp_knowledge_url:
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        name="knowledge",
                        url=self._settings.mcp_knowledge_url,
                        scope=self._settings.mcp_knowledge_scope,
                        timeout_seconds=self._settings.mcp_knowledge_timeout_seconds,
                        max_retries=self._settings.mcp_max_retries,
                        retry_backoff_seconds=self._settings.mcp_retry_backoff_seconds,
                    ),
                    self._settings.internal_jwt_secret,
                )
            )
        if self._settings.mcp_formulation_url:
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        name="formulation",
                        url=self._settings.mcp_formulation_url,
                        scope=self._settings.mcp_formulation_scope,
                        timeout_seconds=self._settings.mcp_timeout_seconds,
                        max_retries=self._settings.mcp_max_retries,
                        retry_backoff_seconds=self._settings.mcp_retry_backoff_seconds,
                    ),
                    self._settings.internal_jwt_secret,
                )
            )
        if self._settings.mcp_templates_url:
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        name="templates",
                        url=self._settings.mcp_templates_url,
                        scope=self._settings.mcp_templates_scope,
                        timeout_seconds=self._settings.mcp_timeout_seconds,
                        max_retries=self._settings.mcp_max_retries,
                        retry_backoff_seconds=self._settings.mcp_retry_backoff_seconds,
                    ),
                    self._settings.internal_jwt_secret,
                )
            )
        return McpToolRegistry(clients, catalog)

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
            skills = (
                SkillRegistry.from_directory(Path(self._settings.skills_dir))
                if self._settings.skills_dir
                else SkillRegistry.default()
            )
            catalog = ToolCatalog.default()
            skills.validate_bound_tools(catalog)
            mcp_registry = self.build_mcp_registry(catalog)
            await mcp_registry.discover()
            tools = {
                **DemoScript.tools_for(self._settings.fake_llm_script),
                **mcp_registry.invokers(),
            }
            rules = DeterministicReviewRules.default(skills, catalog)
            llm, classifier = self._build_llm_and_classifier()
            policy = ReviewPolicy(
                rules,
                classifier,
                max_calls_per_window=self._settings.review_call_rate_limit,
                window_seconds=self._settings.review_call_rate_window_seconds,
            )
            events = RedisEventWriter(
                self._settings.redis_url,
                maxlen=self._settings.event_stream_maxlen,
                ttl_seconds=self._settings.event_stream_ttl_seconds,
            )
            graph = ReActGraph(
                llm,
                tools=tools,
                checkpointer=checkpointer,
                policy=policy,
                skills=skills,
                catalog=catalog,
                events=events,
            ).compile()
        except Exception:
            await self.aclose_llm()
            raise
        self._pool = pool
        self._events = events
        self._orchestrator = RunOrchestrator(
            graph,
            events,
            idempotency=InMemoryIdempotencyStore(),
            skills=skills,
            llm_timeout_seconds=self._settings.llm_timeout_seconds,
        )
        self._handoff_runner = HandoffDraftRunner(graph, HandoffDraftGraph(llm).compile(), skills)
        self._handoff_consumer = HandoffConsumer(
            RuntimeHandoffInitializer(graph, self._orchestrator),
            events,
            redis_url=self._settings.redis_url,
            group=self._settings.handoff_consumer_group,
            claim_idle_ms=self._settings.handoff_claim_idle_ms,
        )
        if self._settings.handoff_consumer_enabled:
            self._handoff_task = asyncio.create_task(self._handoff_consumer.run_forever())
        try:
            yield
        finally:
            if self._handoff_task is not None:
                self._handoff_task.cancel()
                await asyncio.gather(self._handoff_task, return_exceptions=True)
                self._handoff_task = None
            if self._handoff_consumer is not None:
                await self._handoff_consumer.aclose()
                self._handoff_consumer = None
            self._handoff_runner = None
            await self._runs.aclose()
            await events.close()
            await pool.close()
            self._pool = None
            self._events = None
            self._orchestrator = None
            await self.aclose_llm()

    async def request_id_middleware(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
        tokens = LogContext.bind(request_id=request_id)
        started = time.monotonic()
        try:
            response = await call_next(request)
        finally:
            LogContext.reset(tokens)
        route = request.scope.get("route")
        route_path = getattr(route, "path", None) or request.url.path
        RuntimeMetrics.service().record_http(
            method=request.method,
            route=route_path,
            status=response.status_code,
            duration_seconds=time.monotonic() - started,
        )
        response.headers["X-Request-ID"] = request_id
        return response

    async def refresh_queue_metrics(self) -> None:
        if self._events is None:
            return
        try:
            length = await self._events.stream_length(HandoffEventStream.key())
        except Exception:
            logger.warning("failed to read handoff stream depth", exc_info=True)
            return
        RuntimeMetrics.service().set_queue_depth("handoff_events", length)

    async def metrics(self) -> Response:
        await self.refresh_queue_metrics()
        metrics = RuntimeMetrics.service()
        return Response(content=metrics.render(), media_type=metrics.content_type)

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
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            self._runs.start(session_id, run_id, self._orchestrator.run(payload, run_id))
        return RunAccepted(run_id=run_id)

    async def resume_run(
        self,
        session_id: str,
        payload: RuntimeResumeRequest,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")],
        claims: Annotated[dict[str, Any], Depends(resume_token_verifier)],
    ) -> RunAccepted:
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        if not idempotency_key:
            raise HTTPException(status_code=400, detail="Idempotency-Key header is required")
        if idempotency_key != payload.idempotency_key:
            raise HTTPException(status_code=400, detail="Idempotency-Key mismatch")
        if self._orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        run_id = str(Uuid7.new())
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            try:
                accepted = await self._orchestrator.begin_resume(payload, run_id)
            except InterruptNotPending as exc:
                raise HTTPException(status_code=409, detail="interrupt not pending") from exc
            if accepted == run_id:
                self._runs.start(
                    session_id, run_id, self._orchestrator.execute_resume(payload, run_id)
                )
        return RunAccepted(run_id=accepted)

    async def draft_handoff(
        self,
        session_id: str,
        payload: HandoffDraftRequest,
        claims: Annotated[dict[str, Any], Depends(handoff_token_verifier)],
    ) -> HandoffDraft:
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        if self._handoff_runner is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            try:
                return await self._handoff_runner.draft(UUID(session_id), payload.instruction)
            except HandoffDraftUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except HandoffDraftError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

    async def cancel_run(
        self,
        session_id: str,
        payload: RuntimeCancelRequest,
        claims: Annotated[dict[str, Any], Depends(cancel_token_verifier)],
    ) -> RunCancelled:
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        if self._orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            cancelled = await self._runs.cancel(session_id, payload.run_id)
        return RunCancelled(cancelled=cancelled, run_id=payload.run_id)


app = RuntimeApplication().app

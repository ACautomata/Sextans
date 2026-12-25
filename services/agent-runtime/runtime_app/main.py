from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans_common import HandoffEventStream, LogContext, LoggingSetup, Uuid7
from sextans_contracts import (
    ErrorCode,
    HandoffDraft,
    HandoffDraftRequest,
    RunAccepted,
    RunCancelled,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    TeammateCancelRequest,
    TeammateRunRequest,
)
from sextans_llm_provider import LLMProvider, ModelPurpose

from runtime_app.archive.capacity import ArchiveCapacityPolicy
from runtime_app.archive.postgres import PostgresArchiveRecorder
from runtime_app.archive.readiness import ArchiveReadinessProbe
from runtime_app.archive.storage import MinioArchiveObjectStore
from runtime_app.auth import InternalTokenVerifier
from runtime_app.collaboration import ActorCheckpointGateway, TeammateRunCoordinator
from runtime_app.config import Settings
from runtime_app.context import ContextBudget
from runtime_app.declaration_store import PostgresDeclarationReceiptStore
from runtime_app.demo import DemoScript
from runtime_app.events import RedisEventWriter
from runtime_app.gate.model import InterruptNotPending
from runtime_app.gate.postgres_idempotency import OperationResumeReceiptStore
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
from runtime_app.operation_events import (
    DeterministicOperation,
    DurableOperationDelivery,
    HttpOperationEventPublisher,
)
from runtime_app.postgres_operations import PostgresOperationStore
from runtime_app.review.classifier import LlmReviewClassifier, ScriptedReviewClassifier
from runtime_app.review.policy import ReviewPolicy
from runtime_app.review.rules import DeterministicReviewRules
from runtime_app.runner import RunOrchestrator
from runtime_app.runs import RedisInflightRunStore, RunBusy, RunCapacityExceeded, RunRegistry
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


class RuntimeApplication:
    """Owns the agent runtime's resources, routes, and request lifecycle."""

    SCOPE_RUN = "runtime:run"
    SCOPE_RESUME = "runtime:resume"
    SCOPE_CANCEL = "runtime:cancel"
    SCOPE_HANDOFF_DRAFT = "runtime:handoff_draft"
    SCOPE_TEAMMATE = "runtime:teammate"

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or Settings.from_env()
        self._verifiers = {
            scope: InternalTokenVerifier(self._settings.internal_jwt_secret, scope)
            for scope in (
                self.SCOPE_RUN,
                self.SCOPE_RESUME,
                self.SCOPE_CANCEL,
                self.SCOPE_HANDOFF_DRAFT,
                self.SCOPE_TEAMMATE,
            )
        }
        self._pool: AsyncConnectionPool | None = None
        self._archive_pool: AsyncConnectionPool | None = None
        self._events: RedisEventWriter | None = None
        self._orchestrator: RunOrchestrator | None = None
        self._archive_readiness: ArchiveReadinessProbe | None = None
        self._teammates: TeammateRunCoordinator | None = None
        self._llm_provider: LLMProvider | None = None
        self._handoff_runner: HandoffDraftRunner | None = None
        self._handoff_consumer: HandoffConsumer | None = None
        self._operations: PostgresOperationStore | None = None
        self._operation_publisher: HttpOperationEventPublisher | None = None
        self._demo_operation: DeterministicOperation | None = None
        self._operation_delivery: DurableOperationDelivery | None = None
        self._runs = RunRegistry(max_concurrent_runs=self._settings.max_concurrent_runs)
        self._teammate_runs = RunRegistry(
            max_concurrent_runs=self._settings.max_concurrent_runs,
            retain_cancellations=True,
        )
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

        self.app.add_api_route(
            "/internal/research-tasks/{task_id}/teammates/{teammate_id}/runs",
            self.start_teammate,
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
            response_model=RunAccepted,
        )
        self.app.add_api_route(
            "/internal/research-tasks/{task_id}/teammates/{teammate_id}/cancel",
            self.cancel_teammate,
            methods=["POST"],
            response_model=RunCancelled,
        )

    def _build_llm_and_classifier(self) -> tuple[Any, Any]:
        turns = DemoScript.turns_for(self._settings.fake_llm_script)
        if turns is not None:
            delivery = self._settings.fake_llm_script == "delivery_demo"
            model = ScriptedToolModel(
                turns=turns,
                turn_builder=DemoScript.delivery_turn if delivery else None,
            )
            return model, ScriptedReviewClassifier()
        provider = self._ensure_llm_provider()
        llm = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
        classifier = (
            LlmReviewClassifier(LangChainChatModel(provider.chat_model(ModelPurpose.AUTO_REVIEW)))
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
        if self._settings.mcp_collaboration_url:
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        url=self._settings.mcp_collaboration_url,
                        name="collaboration",
                        scope=self._settings.mcp_collaboration_scope,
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
        if self._settings.mcp_memory_url:
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        name="memory",
                        url=self._settings.mcp_memory_url,
                        scope=self._settings.mcp_memory_scope,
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

    def verify_token(self, scope: str, authorization: str | None) -> dict[str, Any]:
        return self._verifiers[scope](authorization)

    @staticmethod
    def verify_actor(claims: dict[str, Any], actor_kind: str, actor_id: str) -> None:
        if actor_kind == "teammate" and (
            claims.get("actor_kind") != actor_kind or claims.get("actor_id") != actor_id
        ):
            raise HTTPException(status_code=403, detail="actor scope mismatch")

    async def _guarded_run(
        self,
        session_id: str,
        tenant_id: str,
        run_id: str,
        coro_factory: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        try:
            await coro_factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("run %s failed for session %s", run_id, session_id)
            await self._report_run_failure(session_id, tenant_id, run_id)

    async def reconcile_inflight_runs(self) -> None:
        try:
            orphans = await self._runs.startup()
        except Exception:
            logger.warning("failed to reconcile inflight runs", exc_info=True)
            return
        for orphan in orphans:
            with LogContext.bound(tenant_id=orphan.tenant_id, session_id=orphan.session_id):
                logger.warning(
                    "reconciling orphaned run %s after runtime restart or instance failure",
                    orphan.run_id,
                )
                await self._report_run_failure(
                    orphan.session_id,
                    orphan.tenant_id,
                    orphan.run_id,
                    message="服务重启导致运行中断，请重试",
                )

    async def _reconcile_inflight_loop(self) -> None:
        interval = self._settings.inflight_reconcile_interval_seconds
        while True:
            await asyncio.sleep(interval)
            await self.reconcile_inflight_runs()

    async def _report_run_failure(
        self,
        session_id: str,
        tenant_id: str,
        run_id: str,
        message: str = "回复生成失败，请重试",
    ) -> None:
        orchestrator = self._orchestrator
        if orchestrator is None:
            return
        try:
            await orchestrator.report_failure(
                UUID(session_id),
                UUID(tenant_id),
                run_id,
                ErrorCode.INTERNAL,
                message,
            )
        except Exception:
            logger.exception("failed to emit error event for run %s", run_id)

    async def recover_waiting_operations(self) -> int:
        """Replay terminal facts into durable intake after a transport/runtime restart."""
        if self._orchestrator is None or self._operation_delivery is None:
            return 0
        try:
            return await self._operation_delivery.recover(ActorCheckpointGateway(self))
        except Exception:
            logger.exception("operation recovery failed")
            return 0

    async def _recover_waiting_operations_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            await self.recover_waiting_operations()

    @asynccontextmanager
    async def lifespan(self, app: FastAPI):
        LoggingSetup.configure_from_env("agent-runtime")
        provider = self._ensure_llm_provider()
        pool: AsyncConnectionPool | None = None
        archive_pool: AsyncConnectionPool | None = None
        try:
            await provider.validate_startup()
            conninfo = self._settings.conninfo("runtime_checkpoint")
            async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
                await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
            pool = AsyncConnectionPool(
                conninfo=conninfo,
                open=False,
                check=AsyncConnectionPool.check_connection,
                max_idle=30,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
            )
            await pool.open()
            checkpointer = AsyncPostgresSaver(pool)
            await checkpointer.setup()
            operations = PostgresOperationStore(pool)
            await operations.setup()
            declarations = PostgresDeclarationReceiptStore(pool)
            await declarations.setup()
            from minio import Minio

            async with await psycopg.AsyncConnection.connect(
                self._settings.conninfo("session"), autocommit=True
            ) as archive_connection:
                await archive_connection.execute("SELECT 1 FROM raw_archive_record LIMIT 0")
            objects = MinioArchiveObjectStore(
                Minio(
                    self._settings.minio_endpoint,
                    access_key=self._settings.minio_access_key,
                    secret_key=self._settings.minio_secret_key,
                    secure=self._settings.minio_secure,
                ),
                self._settings.raw_archive_bucket,
            )
            archive_pool = AsyncConnectionPool(
                conninfo=self._settings.conninfo("session"),
                open=False,
                check=AsyncConnectionPool.check_connection,
                max_idle=30,
                kwargs={"autocommit": True, "prepare_threshold": 0},
            )
            await archive_pool.open()
            archive = PostgresArchiveRecorder(
                archive_pool,
                objects,
                ArchiveCapacityPolicy(
                    self._settings.archive_warning_bytes,
                    self._settings.archive_fail_closed_bytes,
                ),
            )
            self._archive_readiness = ArchiveReadinessProbe(
                objects,
                ArchiveCapacityPolicy(
                    self._settings.archive_warning_bytes,
                    self._settings.archive_fail_closed_bytes,
                ),
            )
            skills = (
                SkillRegistry.from_directory(Path(self._settings.skills_dir))
                if self._settings.skills_dir
                else SkillRegistry.default()
            )
            catalog = ToolCatalog.default()
            skills.validate_bound_tools(catalog)
            mcp_registry = self.build_mcp_registry(catalog)
            await mcp_registry.discover()
            operation_publisher = HttpOperationEventPublisher(
                self._settings.control_plane_url, self._settings.internal_jwt_secret
            )
            operation_delivery = DurableOperationDelivery(operations, operation_publisher)
            script = self._settings.fake_llm_script
            demo_operation = DeterministicOperation(
                operation_delivery,
                self._settings.async_demo_delay_seconds,
                tool_name="get_compound" if script == "delivery_demo" else "compute_properties",
            )
            tools = {
                **DemoScript.tools_for(script),
                **mcp_registry.invokers(),
                **({"compute_properties": demo_operation} if script == "async_demo" else {}),
                # The delivery drill exercises one deterministic async operation so
                # backup/restore acceptance covers a delivered actor-operation lease.
                **({"get_compound": demo_operation} if script == "delivery_demo" else {}),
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
            context_budget = ContextBudget(
                max_tokens=self._settings.context_max_tokens,
                tool_output_max_chars=self._settings.tool_output_max_chars,
            )
            graph = ReActGraph(
                llm,
                tools=tools,
                checkpointer=checkpointer,
                policy=policy,
                skills=skills,
                catalog=catalog,
                events=events,
                context_budget=context_budget,
                operations=operations,
                declarations=declarations,
                archive=archive,
            ).compile()
        except Exception:
            if archive_pool is not None:
                await archive_pool.close()
            if pool is not None:
                await pool.close()
            await self.aclose_llm()
            raise
        self._pool = pool
        self._archive_pool = archive_pool
        self._events = events
        self._operations = operations
        self._operation_publisher = operation_publisher
        self._operation_delivery = operation_delivery
        self._demo_operation = demo_operation
        self._orchestrator = RunOrchestrator(
            graph,
            events,
            idempotency=OperationResumeReceiptStore(operations),
            skills=skills,
            run_timeout_seconds=self._settings.run_timeout_seconds,
            operations=operations,
            declarations=declarations,
            archive=archive,
        )
        self._teammates = TeammateRunCoordinator(self._orchestrator)
        self._handoff_runner = HandoffDraftRunner(
            graph,
            HandoffDraftGraph(llm, context_budget=context_budget).compile(),
            skills,
        )
        self._handoff_consumer = HandoffConsumer(
            RuntimeHandoffInitializer(graph, self._orchestrator),
            events,
            redis_url=self._settings.redis_url,
            group=self._settings.handoff_consumer_group,
            claim_idle_ms=self._settings.handoff_claim_idle_ms,
        )
        self._runs = RunRegistry(
            max_concurrent_runs=self._settings.max_concurrent_runs,
            inflight=RedisInflightRunStore(self._settings.redis_url),
        )
        await self.reconcile_inflight_runs()
        await self.recover_waiting_operations()
        operation_recovery_task = asyncio.create_task(self._recover_waiting_operations_loop())
        handoff_task = (
            asyncio.create_task(self._handoff_consumer.run_forever())
            if self._settings.handoff_consumer_enabled
            else None
        )
        reconcile_task = asyncio.create_task(self._reconcile_inflight_loop())
        try:
            yield
        finally:
            operation_recovery_task.cancel()
            await asyncio.gather(operation_recovery_task, return_exceptions=True)
            reconcile_task.cancel()
            await asyncio.gather(reconcile_task, return_exceptions=True)
            if handoff_task is not None:
                handoff_task.cancel()
                await asyncio.gather(handoff_task, return_exceptions=True)
            if self._handoff_consumer is not None:
                await self._handoff_consumer.aclose()
                self._handoff_consumer = None
            self._handoff_runner = None
            if self._demo_operation is not None:
                await self._demo_operation.aclose()
                self._demo_operation = None
            if self._operation_publisher is not None:
                await self._operation_publisher.aclose()
                self._operation_publisher = None
            await self._teammate_runs.aclose()
            await self._runs.aclose()
            await events.close()
            if self._archive_pool is not None:
                await self._archive_pool.close()
                self._archive_pool = None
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
        try:
            checks["archive_objects"] = (
                "ok"
                if self._archive_readiness is not None and await self._archive_readiness.ready()
                else "error"
            )
        except Exception:
            checks["archive_objects"] = "error"
        healthy = all(v == "ok" for v in checks.values())
        return JSONResponse(
            {"status": "ok" if healthy else "degraded", "checks": checks},
            status_code=200 if healthy else 503,
        )

    async def _launch_run(
        self,
        session_id: str,
        tenant_id: str,
        run_id: str,
        coro_factory: Callable[[], Coroutine[Any, Any, None]],
        *,
        teammate: bool = False,
    ) -> None:
        registry = self._teammate_runs if teammate else self._runs
        try:
            started = await registry.start(session_id, run_id, coro_factory, tenant_id=tenant_id)
        except RunCapacityExceeded as exc:
            raise HTTPException(status_code=429, detail="too many concurrent runs") from exc
        except RunBusy as exc:
            raise HTTPException(status_code=409, detail="main run already active") from exc
        if started is None:
            raise HTTPException(status_code=409, detail="actor run is cancelled")

    async def start_run(
        self,
        session_id: str,
        payload: RuntimeRunRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> RunAccepted:
        claims = self.verify_token(self.SCOPE_RUN, authorization)
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        actor = payload.resume if payload.resume is not None else payload
        self.verify_actor(claims, actor.actor_kind, actor.actor_id)
        orchestrator = (
            self._teammates.runner
            if payload.resume is not None
            and payload.resume.actor_kind == "teammate"
            and self._teammates is not None
            else self._orchestrator
        )
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        run_id = payload.run_id or str(Uuid7.new())
        tenant_id = str(payload.tenant_id)
        execution_id = (
            payload.resume.execution_id
            if payload.resume is not None and payload.resume.execution_id
            else payload.execution_id or session_id
        )
        with LogContext.bound(tenant_id=tenant_id, session_id=session_id):
            resume = payload.resume
            if resume is not None:
                try:
                    accepted = await orchestrator.begin_resume(
                        resume,
                        run_id,
                        actor_is_cancelled=self._teammate_runs.is_cancelled(execution_id),
                    )
                except InterruptNotPending as exc:
                    raise HTTPException(status_code=409, detail="interrupt not pending") from exc
                if accepted != run_id:
                    await orchestrator.finish_ignored(payload.session_id, payload.tenant_id, run_id)
                    return RunAccepted(run_id=accepted)
            try:
                await self._launch_run(
                    execution_id,
                    tenant_id,
                    run_id,
                    lambda: self._guarded_run(
                        session_id,
                        tenant_id,
                        run_id,
                        lambda: (
                            orchestrator.execute_resume(resume, run_id)
                            if resume is not None
                            else orchestrator.wake(payload, run_id)
                            if payload.wakeups
                            else orchestrator.run(payload, run_id)
                        ),
                    ),
                    teammate=(
                        payload.resume.actor_kind == "teammate"
                        if payload.resume is not None
                        else payload.actor_kind == "teammate"
                    ),
                )
            except HTTPException:
                if resume is not None:
                    await orchestrator.discard_resume(resume)
                raise
        return RunAccepted(run_id=run_id)

    async def start_teammate(
        self,
        task_id: str,
        teammate_id: str,
        payload: TeammateRunRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> RunAccepted:
        claims = self.verify_token(self.SCOPE_TEAMMATE, authorization)
        if (
            str(payload.research_task_id) != task_id
            or str(payload.teammate_id) != teammate_id
            or claims.get("teammate_id") != teammate_id
            or claims.get("tenant_id") != str(payload.tenant_id)
            or claims.get("actor_id") != payload.actor_id
        ):
            raise HTTPException(status_code=403, detail="teammate scope mismatch")
        if self._teammates is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        if self._teammate_runs.is_cancelled(f"teammate:{teammate_id}"):
            raise HTTPException(status_code=409, detail="teammate run is cancelled")
        try:
            await self._teammate_runs.start(
                f"teammate:{teammate_id}",
                payload.run_id,
                lambda: self._teammates.execute(payload),
                tenant_id=str(payload.tenant_id),
            )
        except RunBusy as exc:
            raise HTTPException(status_code=409, detail="teammate run already active") from exc
        except RunCapacityExceeded as exc:
            raise HTTPException(status_code=429, detail="teammate capacity reached") from exc
        return RunAccepted(run_id=payload.run_id)

    async def cancel_teammate(
        self,
        task_id: str,
        teammate_id: str,
        payload: TeammateCancelRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> RunCancelled:
        claims = self.verify_token(self.SCOPE_TEAMMATE, authorization)
        if (
            str(payload.research_task_id) != task_id
            or str(payload.teammate_id) != teammate_id
            or claims.get("teammate_id") != teammate_id
            or claims.get("tenant_id") != str(payload.tenant_id)
            or claims.get("actor_id") != payload.actor_id
        ):
            raise HTTPException(status_code=403, detail="teammate scope mismatch")
        cancelled = await self._teammate_runs.cancel(f"teammate:{teammate_id}", payload.run_id)
        return RunCancelled(cancelled=cancelled, run_id=payload.run_id)

    async def resume_run(
        self,
        session_id: str,
        payload: RuntimeResumeRequest,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")],
        authorization: Annotated[str | None, Header()] = None,
    ) -> RunAccepted:
        claims = self.verify_token(self.SCOPE_RESUME, authorization)
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        self.verify_actor(claims, payload.actor_kind, payload.actor_id)
        if not idempotency_key:
            raise HTTPException(status_code=400, detail="Idempotency-Key header is required")
        if idempotency_key != payload.idempotency_key:
            raise HTTPException(status_code=400, detail="Idempotency-Key mismatch")
        orchestrator = (
            self._teammates.runner
            if payload.actor_kind == "teammate" and self._teammates is not None
            else self._orchestrator
        )
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        run_id = payload.run_id or str(Uuid7.new())
        tenant_id = str(payload.tenant_id)
        execution_id = payload.execution_id or session_id
        with LogContext.bound(tenant_id=tenant_id, session_id=session_id):
            try:
                accepted = await orchestrator.begin_resume(
                    payload,
                    run_id,
                    actor_is_cancelled=self._teammate_runs.is_cancelled(execution_id),
                )
            except InterruptNotPending as exc:
                raise HTTPException(status_code=409, detail="interrupt not pending") from exc
            if accepted == run_id:
                try:
                    await self._launch_run(
                        execution_id,
                        tenant_id,
                        run_id,
                        lambda: self._guarded_run(
                            session_id,
                            tenant_id,
                            run_id,
                            lambda: orchestrator.execute_resume(payload, run_id),
                        ),
                        teammate=payload.actor_kind == "teammate",
                    )
                except HTTPException:
                    await orchestrator.discard_resume(payload)
                    raise
        return RunAccepted(run_id=accepted)

    async def draft_handoff(
        self,
        session_id: str,
        payload: HandoffDraftRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> HandoffDraft:
        claims = self.verify_token(self.SCOPE_HANDOFF_DRAFT, authorization)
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
        authorization: Annotated[str | None, Header()] = None,
    ) -> RunCancelled:
        claims = self.verify_token(self.SCOPE_CANCEL, authorization)
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        if self._orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            cancelled = await self._runs.cancel(session_id, payload.run_id)
        return RunCancelled(cancelled=cancelled, run_id=payload.run_id)


def main() -> FastAPI:
    return RuntimeApplication().app

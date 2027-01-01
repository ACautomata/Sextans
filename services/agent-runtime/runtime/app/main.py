from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from minio import Minio
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans.common import HandoffEventStream, LogContext, LoggingSetup, Uuid7
from sextans.contracts import (
    ActorKind,
    ErrorCode,
    HandoffDraft,
    HandoffDraftRequest,
    ManualCompactRequest,
    ManualCompactResponse,
    RunAccepted,
    RunCancelled,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    TeammateCancelRequest,
    TeammateRunRequest,
)
from sextans.contracts.goals import GOAL_TOOLS
from sextans.llm.provider import LLMProvider, ModelPurpose, ProviderKind

from runtime.app.archive.capacity import ArchiveCapacityPolicy
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.archive.readiness import ArchiveReadinessProbe
from runtime.app.archive.storage import MinioArchiveObjectStore
from runtime.app.authoritative_records import PostgresSourceToolResultReader
from runtime.app.collaboration import ActorCheckpointGateway, TeammateRunCoordinator
from runtime.app.compaction.manual import ManualCompactionService
from runtime.app.compaction.model import (
    CompactionConfig,
    CompactionForbidden,
    CompactionSessionNotFound,
    CompactionTargetNotFound,
)
from runtime.app.compaction.rebuild import ProjectionRebuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.config import Settings
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.declaration_store import PostgresDeclarationReceiptStore
from runtime.app.demo import DemoScript
from runtime.app.events import RedisEventWriter
from runtime.app.execution import ExecutionStack
from runtime.app.gate.idempotency import ResumeInProgress
from runtime.app.gate.model import InterruptNotPending
from runtime.app.gate.postgres_idempotency import OperationResumeReceiptStore
from runtime.app.goal import GoalCommandTool
from runtime.app.goal_budget import GoalMeter
from runtime.app.graph import ReActGraph
from runtime.app.handoff.consumer import HandoffConsumer, RuntimeHandoffInitializer
from runtime.app.handoff.draft import (
    HandoffDraftError,
    HandoffDraftGraph,
    HandoffDraftRunner,
    HandoffDraftUnavailable,
)
from runtime.app.hotnote.postgres import PostgresHotNoteReader
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.llm import LangChainChatModel, ScriptedToolModel
from runtime.app.mcp import McpToolClient, McpToolRegistry
from runtime.app.metrics import RuntimeMetrics
from runtime.app.operation_events import (
    DeterministicOperation,
    DurableOperationDelivery,
    HttpOperationEventPublisher,
)
from runtime.app.operations.repository import OperationStore
from runtime.app.postgres_operations import PostgresOperationStore
from runtime.app.presentation import (
    GenerateInterfaceTool,
    PresentationClassifier,
)
from runtime.app.presentation.classifier import (
    LlmPresentationClassifier,
    ScriptedPresentationClassifier,
)
from runtime.app.presentation_rules import PresentationRulesConfigLoader
from runtime.app.presentation_runtime import PresentationGateFactory
from runtime.app.projection_api import (
    BackfillProjectionHttpRequest,
    BackfillProjectionHttpResponse,
    RebuildProjectionHttpRequest,
    RebuildProjectionHttpResponse,
)
from runtime.app.projection_store import (
    PostgresArchiveContentReader,
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
    PostgresSessionExistenceLookup,
)
from runtime.app.review.classifier import LlmReviewClassifier, ScriptedReviewClassifier
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.review_records import (
    PostgresFormalSolveRecordSource,
    PostgresTeamTaskReviewSource,
)
from runtime.app.runner import RunOrchestrator
from runtime.app.runs import RunBusy, RunCapacityExceeded, RunRegistry
from runtime.app.runtime_state import (
    ExecutionRuntime,
    InternalCallAuthority,
    ModelAccess,
    OperationRuntime,
    RunRegistries,
    RuntimeInfrastructure,
)
from runtime.app.sandbox.gvisor import GvisorConfig, GvisorSandboxProvider
from runtime.app.sandbox.invoker import SandboxBashInvoker
from runtime.app.sandbox.microsandbox import (
    MicrosandboxConfig,
    MicrosandboxSandboxProvider,
)
from runtime.app.sandbox.repository import SandboxProvider
from runtime.app.sandbox.use_case import DraftSandboxService
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


class RuntimeApplication:
    """Owns the agent runtime's resources, routes, and request lifecycle."""

    SCOPE_RUN = "runtime:run"
    SCOPE_RESUME = "runtime:resume"
    SCOPE_CANCEL = "runtime:cancel"
    SCOPE_HANDOFF_DRAFT = "runtime:handoff_draft"
    SCOPE_TEAMMATE = "runtime:teammate"
    SCOPE_PROJECTION_REBUILD = "runtime:projection_rebuild"
    SCOPE_COMPACT = "runtime:compact"

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or Settings.from_env()
        self._authority = InternalCallAuthority(
            self._settings.internal_jwt_secret,
            (
                self.SCOPE_RUN,
                self.SCOPE_RESUME,
                self.SCOPE_CANCEL,
                self.SCOPE_HANDOFF_DRAFT,
                self.SCOPE_TEAMMATE,
                self.SCOPE_PROJECTION_REBUILD,
                self.SCOPE_COMPACT,
            ),
        )
        self._models = ModelAccess(self._settings)
        self._infrastructure = RuntimeInfrastructure()
        self._projection_rebuilder: ProjectionRebuilder | None = None
        self._execution_runtime = ExecutionRuntime()
        self._operations_runtime = OperationRuntime()
        self._run_registries = RunRegistries(
            self._settings.max_concurrent_runs,
            self._settings.redis_url,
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
            "/internal/sessions/{session_id}/compact",
            self.compact_session,
            methods=["POST"],
            response_model=ManualCompactResponse,
        )

        self.app.add_api_route(
            "/internal/research-tasks/{task_id}/teammates/{teammate_id}/runs",
            self.start_teammate,
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
            response_model=RunAccepted,
        )
        self.app.add_api_route(
            "/internal/sessions/{session_id}/projections/rebuild",
            self.rebuild_projection,
            methods=["POST"],
            response_model=RebuildProjectionHttpResponse,
        )
        self.app.add_api_route(
            "/internal/sessions/{session_id}/projections/backfill",
            self.backfill_projections,
            methods=["POST"],
            response_model=BackfillProjectionHttpResponse,
        )
        self.app.add_api_route(
            "/internal/research-tasks/{task_id}/teammates/{teammate_id}/cancel",
            self.cancel_teammate,
            methods=["POST"],
            response_model=RunCancelled,
        )

    # Internal accessors kept for tests that wire focused collaborators directly.
    @property
    def projection_rebuilder(self) -> ProjectionRebuilder | None:
        return self._projection_rebuilder

    @projection_rebuilder.setter
    def projection_rebuilder(self, value: ProjectionRebuilder | None) -> None:
        self._projection_rebuilder = value

    @property
    def _orchestrator(self) -> RunOrchestrator | None:
        return self._execution_runtime.orchestrator

    @_orchestrator.setter
    def _orchestrator(self, value: RunOrchestrator | None) -> None:
        self._execution_runtime.orchestrator = value

    @property
    def _teammates(self) -> TeammateRunCoordinator | None:
        return self._execution_runtime.teammates

    @_teammates.setter
    def _teammates(self, value: TeammateRunCoordinator | None) -> None:
        self._execution_runtime.teammates = value

    @property
    def _manual_compaction(self) -> ManualCompactionService | None:
        return self._execution_runtime.manual_compaction

    @_manual_compaction.setter
    def _manual_compaction(self, value: ManualCompactionService | None) -> None:
        self._execution_runtime.manual_compaction = value

    @property
    def _handoff_runner(self) -> HandoffDraftRunner | None:
        return self._execution_runtime.handoff_runner

    @_handoff_runner.setter
    def _handoff_runner(self, value: HandoffDraftRunner | None) -> None:
        self._execution_runtime.handoff_runner = value

    @property
    def _operations(self) -> OperationStore | None:
        return self._operations_runtime.store

    @_operations.setter
    def _operations(self, value: OperationStore | None) -> None:
        self._operations_runtime.store = value

    @property
    def _operation_publisher(self) -> HttpOperationEventPublisher | None:
        return self._operations_runtime.publisher

    @_operation_publisher.setter
    def _operation_publisher(self, value: HttpOperationEventPublisher | None) -> None:
        self._operations_runtime.publisher = value

    @property
    def _operation_delivery(self) -> DurableOperationDelivery | None:
        return self._operations_runtime.delivery

    @_operation_delivery.setter
    def _operation_delivery(self, value: DurableOperationDelivery | None) -> None:
        self._operations_runtime.delivery = value

    @property
    def _events(self) -> RedisEventWriter | None:
        return self._infrastructure.events

    @_events.setter
    def _events(self, value: RedisEventWriter | None) -> None:
        self._infrastructure.events = value

    @property
    def _runs(self) -> RunRegistry:
        return self._run_registries.runs

    @_runs.setter
    def _runs(self, value: RunRegistry) -> None:
        self._run_registries.runs = value

    @property
    def _teammate_runs(self) -> RunRegistry:
        return self._run_registries.teammate_runs

    @_teammate_runs.setter
    def _teammate_runs(self, value: RunRegistry) -> None:
        self._run_registries.teammate_runs = value

    def _build_presentation_classifier(self) -> PresentationClassifier | None:
        if not self._settings.presentation_classifier_enabled:
            return None
        turns = DemoScript.turns_for(self._settings.fake_llm_script)
        if turns is not None or self._settings.llm.provider is ProviderKind.SCRIPTED:
            return ScriptedPresentationClassifier()
        provider = self._ensure_llm_provider()
        return LlmPresentationClassifier(
            LangChainChatModel(provider.chat_model(ModelPurpose.PRESENTATION_REVIEW))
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
        clients = [
            McpToolClient(server, self._settings.internal_jwt_secret)
            for server in self._settings.mcp_server_configs()
            if server.url
        ]
        return McpToolRegistry(clients, catalog)

    def build_sandbox_provider(self) -> SandboxProvider:
        """Explicitly construct the configured SandboxProvider without fallback."""
        settings = self._settings
        if settings.draft_sandbox_provider == "microsandbox":
            return MicrosandboxSandboxProvider(
                MicrosandboxConfig(
                    image=settings.draft_sandbox_image,
                    image_digest=settings.draft_sandbox_image_digest,
                    memory_bytes=settings.draft_sandbox_memory_bytes,
                    cpus=settings.draft_sandbox_cpus,
                )
            )
        if settings.draft_sandbox_provider == "gvisor":
            return GvisorSandboxProvider(
                GvisorConfig(
                    runsc_path=settings.draft_gvisor_runsc_path,
                    runsc_sha256=settings.draft_gvisor_runsc_sha256,
                    template_rootfs=settings.draft_gvisor_template_rootfs,
                    bundle_root=settings.draft_gvisor_bundle_root,
                    cgroup_parent=settings.draft_gvisor_cgroup_parent,
                )
            )
        raise ValueError(
            f"DRAFT_SANDBOX_PROVIDER 配置无效: {settings.draft_sandbox_provider}"
        )

    def build_sandbox_service(self) -> DraftSandboxService:
        return DraftSandboxService(
            self.build_sandbox_provider(), self._settings.draft_sandbox_config()
        )

    async def draft_sandbox_reaper_loop(self, service: DraftSandboxService) -> None:
        interval = self._settings.draft_sandbox_reap_interval_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                await service.reap_expired()
            except Exception:
                logger.warning("草稿沙箱闲置工作区回收失败", exc_info=True)

    def _ensure_llm_provider(self) -> LLMProvider:
        return self._models.provider()

    async def validate_llm_startup(self) -> None:
        provider = self._ensure_llm_provider()
        await provider.validate_startup()

    async def aclose_llm(self) -> None:
        await self._models.close()

    def verify_token(self, scope: str, authorization: str | None) -> dict[str, Any]:
        return self._authority.verify(scope, authorization)

    @staticmethod
    def verify_actor(claims: dict[str, Any], actor_kind: str, actor_id: str) -> None:
        if ActorKind.is_teammate(actor_kind) and (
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
            orphans = await self._run_registries.runs.startup()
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
        orchestrator = self._execution_runtime.orchestrator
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
        delivery = self._operations_runtime.delivery
        if self._execution_runtime.orchestrator is None or delivery is None:
            return 0
        try:
            return await delivery.recover(ActorCheckpointGateway(self))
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
        sandbox_service: DraftSandboxService | None = None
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
            meter = GoalMeter(
                self._settings.control_plane_url, self._settings.internal_jwt_secret, pool=pool
            )
            await meter.setup()
            operations = PostgresOperationStore(pool)
            await operations.setup()
            declarations = PostgresDeclarationReceiptStore(pool)
            await declarations.setup()
            projection_repository = PostgresProjectionRepository(pool)
            await projection_repository.setup()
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
            archive_sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)
            archive_content_reader = PostgresArchiveContentReader(archive_pool, objects)
            archive = PostgresArchiveRecorder(
                archive_pool,
                objects,
                ArchiveCapacityPolicy(
                    self._settings.archive_warning_bytes,
                    self._settings.archive_fail_closed_bytes,
                ),
            )
            archive_readiness = ArchiveReadinessProbe(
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
            sandbox_service = self.build_sandbox_service()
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
                **{
                    name: GoalCommandTool(
                        self._settings.control_plane_url,self._settings.internal_jwt_secret,name
                    ) for name in GOAL_TOOLS if name != "get_goal"
                },
                **mcp_registry.invokers(),
                "generate_interface": GenerateInterfaceTool(),
                "Bash": SandboxBashInvoker(sandbox_service),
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
                window_tokens=self._settings.context_window_tokens,
                output_reserve_tokens=self._settings.llm.max_output_tokens,
                mcp_tool_names=catalog.mcp_tool_names(),
            )
            tool_result_retention = ToolResultRetention(
                max_result_chars=self._settings.tool_result_checkpoint_max_chars,
                max_session_chars=self._settings.tool_result_session_max_chars,
            )
            handoff_draft_budget = ContextBudget(
                max_tokens=self._settings.resolved_handoff_draft_max_tokens,
                tool_output_max_chars=self._settings.tool_output_max_chars,
                window_tokens=self._settings.context_window_tokens,
                output_reserve_tokens=self._settings.llm.max_output_tokens,
                mcp_tool_names=frozenset(),
            )
            interface_spec = InterfaceLibrary.default()
            rules_config = PresentationRulesConfigLoader().load()
            gate_factory = PresentationGateFactory(interface_spec)
            presentation = gate_factory.build(
                classifier=self._build_presentation_classifier(),
                timeout_seconds=(self._settings.presentation_classifier_timeout_seconds),
                source_reader=PostgresSourceToolResultReader(archive_pool, objects, catalog),
                rules_config=rules_config,
            )
            execution = ExecutionStack(
                llm=llm,
                tools=tools,
                skills=skills,
                catalog=catalog,
                policy=policy,
                events=events,
                operations=operations,
                declarations=declarations,
                archive=archive,
                context_budget=context_budget,
                presentation=presentation,
                interface_prompt=interface_spec.system_prompt,
                tool_result_retention=tool_result_retention,
                formal_solve_source=PostgresFormalSolveRecordSource(archive_pool),
                team_task_source=PostgresTeamTaskReviewSource(archive_pool),
                compaction_config=CompactionConfig(
                    trigger_fraction=self._settings.compact_trigger_fraction,
                    tail_fraction=self._settings.compact_tail_fraction,
                    sync_p95_target_ms=self._settings.compact_sync_p95_target_ms,
                    failure_threshold=self._settings.compact_failure_threshold,
                ),
                projection_repository=projection_repository,
                archive_sequence_lookup=archive_sequence_lookup,
                archive_content_reader=archive_content_reader,
                hot_note_reader=PostgresHotNoteReader(archive_pool),
            )
            graph = ReActGraph(llm, checkpointer=checkpointer, execution=execution).compile()
            self._projection_rebuilder = ProjectionRebuilder(
                repository=projection_repository,
                archive=archive,
                registry=AlgorithmRegistry.default(context_budget),
            )
        except Exception:
            if sandbox_service is not None:
                await sandbox_service.close()
            if archive_pool is not None:
                await archive_pool.close()
            if pool is not None:
                await pool.close()
            await self.aclose_llm()
            raise
        self._infrastructure.install(
            pool=pool,
            archive_pool=archive_pool,
            events=events,
            archive_readiness=archive_readiness,
        )
        self._operations_runtime.install(
            store=operations,
            publisher=operation_publisher,
            delivery=operation_delivery,
            demo_operation=demo_operation,
        )
        orchestrator = RunOrchestrator(
            graph,
            events,
            goal_meter=meter,
            idempotency=OperationResumeReceiptStore(operations),
            skills=skills,
            run_timeout_seconds=self._settings.run_timeout_seconds,
            operations=operations,
            declarations=declarations,
            archive=archive,
            tool_result_retention=tool_result_retention,
        )
        teammates = TeammateRunCoordinator(orchestrator)
        assert execution.compactor is not None
        manual_compaction = ManualCompactionService(
            compactor=execution.compactor,
            checkpoints=orchestrator,
            prompts=execution.context_assembly,
            sessions=PostgresSessionExistenceLookup(archive_pool),
        )
        handoff_runner = HandoffDraftRunner(
            graph,
            HandoffDraftGraph(llm, context_budget=handoff_draft_budget).compile(),
            skills,
        )
        handoff_consumer = HandoffConsumer(
            RuntimeHandoffInitializer(graph, orchestrator),
            events,
            redis_url=self._settings.redis_url,
            group=self._settings.handoff_consumer_group,
            claim_idle_ms=self._settings.handoff_claim_idle_ms,
        )
        self._execution_runtime.install(
            orchestrator=orchestrator,
            teammates=teammates,
            handoff_runner=handoff_runner,
            handoff_consumer=handoff_consumer,
            manual_compaction=manual_compaction,
        )
        self._run_registries.enable_durable_inflight()
        await self.reconcile_inflight_runs()
        await self.recover_waiting_operations()
        settlement_task = asyncio.create_task(meter.recover())
        operation_recovery_task = asyncio.create_task(self._recover_waiting_operations_loop())
        handoff_task = (
            asyncio.create_task(handoff_consumer.run_forever())
            if self._settings.handoff_consumer_enabled
            else None
        )
        reconcile_task = asyncio.create_task(self._reconcile_inflight_loop())
        draft_sandbox_reaper_task = asyncio.create_task(
            self.draft_sandbox_reaper_loop(sandbox_service)
        )
        try:
            yield
        finally:
            draft_sandbox_reaper_task.cancel()
            await asyncio.gather(
                draft_sandbox_reaper_task, return_exceptions=True
            )
            await sandbox_service.close()
            settlement_task.cancel()
            await asyncio.gather(settlement_task, return_exceptions=True)
            operation_recovery_task.cancel()
            await asyncio.gather(operation_recovery_task, return_exceptions=True)
            reconcile_task.cancel()
            await asyncio.gather(reconcile_task, return_exceptions=True)
            if handoff_task is not None:
                handoff_task.cancel()
                await asyncio.gather(handoff_task, return_exceptions=True)
            await self._execution_runtime.close_handoff()
            await self._operations_runtime.close()
            await self._run_registries.close()
            await self._infrastructure.close()
            self._projection_rebuilder = None
            self._execution_runtime.clear_orchestrator()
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
        if self._infrastructure.events is None:
            return
        try:
            length = await self._infrastructure.stream_depth(HandoffEventStream.key())
        except Exception:
            logger.warning("failed to read handoff stream depth", exc_info=True)
            return
        if length is not None:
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
            await self._infrastructure.check_postgres()
            checks["postgres"] = "ok"
        except Exception:
            checks["postgres"] = "error"
        try:
            checks["redis"] = "ok" if await self._infrastructure.check_redis() else "error"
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
                "ok" if await self._infrastructure.check_archive_objects() else "error"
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
        before_start: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        registry = self._run_registries.teammate_runs if teammate else self._run_registries.runs
        try:
            started = await registry.start(
                session_id, run_id, coro_factory, tenant_id=tenant_id, before_start=before_start
            )
        except ResumeInProgress as exc:
            raise HTTPException(status_code=503, detail="resume in progress") from exc
        except RunCapacityExceeded as exc:
            raise HTTPException(status_code=429, detail="too many concurrent runs") from exc
        except RunBusy as exc:
            raise HTTPException(status_code=409, detail="main run already active") from exc
        if started is None:
            raise HTTPException(status_code=409, detail="actor run is cancelled")

    async def rebuild_projection(
        self,
        session_id: str,
        payload: RebuildProjectionHttpRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> RebuildProjectionHttpResponse:
        claims = self.verify_token(self.SCOPE_PROJECTION_REBUILD, authorization)
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        self.verify_actor(claims, payload.actor_kind, payload.actor_id)
        try:
            request = payload.to_domain(UUID(session_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rebuilder = self._projection_rebuilder
        if rebuilder is None:
            raise HTTPException(status_code=503, detail="projection rebuild not ready")
        try:
            result = await rebuilder.rebuild(request)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RebuildProjectionHttpResponse.from_result(result)

    async def backfill_projections(
        self,
        session_id: str,
        payload: BackfillProjectionHttpRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> BackfillProjectionHttpResponse:
        claims = self.verify_token(self.SCOPE_PROJECTION_REBUILD, authorization)
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        self.verify_actor(claims, payload.actor_kind, payload.actor_id)
        try:
            request = payload.to_domain(UUID(session_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rebuilder = self._projection_rebuilder
        if rebuilder is None:
            raise HTTPException(status_code=503, detail="projection rebuild not ready")
        try:
            batch = await rebuilder.backfill(request)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return BackfillProjectionHttpResponse.from_batch(batch)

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
            self._execution_runtime.teammates.runner
            if payload.resume is not None
            and ActorKind.is_teammate(payload.resume.actor_kind)
            and self._execution_runtime.teammates is not None
            else self._execution_runtime.orchestrator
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
                        actor_is_cancelled=self._run_registries.teammate_runs.is_cancelled(
                            execution_id
                        ),
                    )
                except InterruptNotPending as exc:
                    raise HTTPException(status_code=409, detail="interrupt not pending") from exc
                except ResumeInProgress as exc:
                    raise HTTPException(status_code=503, detail="resume in progress") from exc
                if not accepted.acquired:
                    if accepted.run_id == run_id:
                        return RunAccepted(run_id=accepted.run_id)
                    ignored_actor = (
                        {"actor_kind": actor.actor_kind, "actor_id": actor.actor_id}
                        if ActorKind.is_teammate(actor.actor_kind)
                        else None
                    )
                    await orchestrator.finish_ignored(
                        payload.session_id, payload.tenant_id, run_id, ignored_actor
                    )
                    return RunAccepted(run_id=accepted.run_id)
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
                            orchestrator.execute_resume(
                                resume, run_id, goal=payload.goal, refresh_goal=True
                            )
                            if resume is not None
                            else orchestrator.wake(payload, run_id)
                            if payload.wakeups
                            else orchestrator.run(payload, run_id)
                        ),
                    ),
                    teammate=(
                        ActorKind.is_teammate(payload.resume.actor_kind)
                        if payload.resume is not None
                        else ActorKind.is_teammate(payload.actor_kind)
                    ),
                    before_start=(
                        (lambda: orchestrator.launch_resume(resume, accepted.attempt_id))
                        if resume is not None
                        else None
                    ),
                )
            except (Exception, asyncio.CancelledError):
                if resume is not None:
                    await orchestrator.discard_resume(resume, accepted.attempt_id)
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
        if self._execution_runtime.teammates is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        if self._run_registries.teammate_runs.is_cancelled(f"teammate:{teammate_id}"):
            raise HTTPException(status_code=409, detail="teammate run is cancelled")
        try:
            await self._run_registries.teammate_runs.start(
                f"teammate:{teammate_id}",
                payload.run_id,
                lambda: self._execution_runtime.teammates.execute(payload),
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
        cancelled = await self._run_registries.teammate_runs.cancel(
            f"teammate:{teammate_id}", payload.run_id
        )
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
            self._execution_runtime.teammates.runner
            if (
                ActorKind.is_teammate(payload.actor_kind)
                and self._execution_runtime.teammates is not None
            )
            else self._execution_runtime.orchestrator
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
                    actor_is_cancelled=self._run_registries.teammate_runs.is_cancelled(
                        execution_id
                    ),
                )
            except InterruptNotPending as exc:
                raise HTTPException(status_code=409, detail="interrupt not pending") from exc
            except ResumeInProgress as exc:
                raise HTTPException(status_code=503, detail="resume in progress") from exc
            if accepted.acquired:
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
                        teammate=ActorKind.is_teammate(payload.actor_kind),
                        before_start=lambda: orchestrator.launch_resume(
                            payload, accepted.attempt_id
                        ),
                    )
                except (Exception, asyncio.CancelledError):
                    await orchestrator.discard_resume(payload, accepted.attempt_id)
                    raise
        return RunAccepted(run_id=accepted.run_id)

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
        if self._execution_runtime.handoff_runner is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            try:
                return await self._execution_runtime.handoff_runner.draft(
                    UUID(session_id), payload.instruction
                )
            except HandoffDraftUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except HandoffDraftError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

    async def compact_session(
        self,
        session_id: str,
        payload: ManualCompactRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> ManualCompactResponse:
        claims = self.verify_token(self.SCOPE_COMPACT, authorization)
        if str(payload.session_id) != session_id:
            raise HTTPException(status_code=400, detail="session_id mismatch")
        if claims.get("tenant_id") != str(payload.tenant_id):
            raise HTTPException(status_code=403, detail="tenant mismatch")
        claim_session = claims.get("session_id")
        if claim_session is not None and str(claim_session) != session_id:
            raise HTTPException(status_code=403, detail="session scope mismatch")
        if claims.get("actor_kind") == "teammate":
            claim_teammate = claims.get("teammate_id")
            if payload.teammate_id is None or (
                claim_teammate is not None and str(payload.teammate_id) != str(claim_teammate)
            ):
                raise HTTPException(status_code=403, detail="actor scope mismatch")
        service = self._execution_runtime.manual_compaction
        if service is None or self._execution_runtime.orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            try:
                result = await service.execute(payload)
            except (CompactionSessionNotFound, CompactionTargetNotFound) as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except CompactionForbidden as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        if (
            claims.get("actor_kind") == "teammate"
            and result.actor_id != claims.get("actor_id")
        ):
            raise HTTPException(status_code=403, detail="actor scope mismatch")
        return result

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
        if self._execution_runtime.orchestrator is None:
            raise HTTPException(status_code=503, detail="runtime not ready")
        with LogContext.bound(tenant_id=str(payload.tenant_id), session_id=session_id):
            cancelled = await self._run_registries.runs.cancel(session_id, payload.run_id)
        return RunCancelled(cancelled=cancelled, run_id=payload.run_id)


def main() -> FastAPI:
    return RuntimeApplication().app

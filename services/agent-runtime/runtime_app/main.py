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
from langchain_core.messages import AIMessage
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

    @staticmethod
    def compute_properties_demo(args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "results": [
                {"smiles": smiles, "mw": 100.0 + index}
                for index, smiles in enumerate(args.get("smiles", []))
            ],
        }

    def demo_tools(self) -> dict[str, Any]:
        return {"compute_properties": self.compute_properties_demo}

    @staticmethod
    def molecule_demo_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "rank_candidates",
                        "args": {
                            "candidates": [
                                {
                                    "molecule_id": "M-001",
                                    "name": "1,3-丙烷磺酸内酯",
                                    "smiles": "O=S1(=O)CCCO1",
                                },
                                {
                                    "molecule_id": "M-002",
                                    "name": "碳酸乙烯酯",
                                    "smiles": "C1COC(=O)O1",
                                },
                                {
                                    "molecule_id": "M-003",
                                    "name": "氟代碳酸乙烯酯",
                                    "smiles": "O=C1OCC(F)O1",
                                },
                            ],
                            "criteria": {
                                "weights": {"homo_ev": -1.0, "lumo_ev": 1.0, "logp": -0.5},
                                "top_k": 3,
                            },
                        },
                        "id": "call-molecule-demo",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已按 HOMO/LUMO 能级与 logP 对候选分子完成排序，"
                    "请审阅候选分子产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    @staticmethod
    def compound_demo_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "碳酸乙烯酯", "top_k": 5},
                        "id": "call-compound-demo",
                    }
                ],
            ),
            AIMessage(content="已从化合物库检索到相关化合物，并整理了候选清单。"),
        ]

    @staticmethod
    def formulation_demo_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "validate_formulation",
                        "args": {
                            "components": [
                                {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                            ],
                            "process_params": {
                                "temperature_c": 45,
                                "water_content_ppm": 12,
                            },
                            "name": "高镍三元电解液候选配方 A",
                        },
                        "id": "call-formulation-validate",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "find_similar_formulations",
                        "args": {
                            "spec": {
                                "components": [
                                    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                                ],
                                "process_params": {
                                    "temperature_c": 45,
                                    "water_content_ppm": 12,
                                },
                            }
                        },
                        "id": "call-formulation-similar",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_knowledge",
                        "args": {"query": "氟代碳酸乙烯酯 成膜添加剂", "top_k": 5},
                        "id": "call-formulation-knowledge",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已完成候选配方的规则校验与历史相似配方检索，并整理了可追溯的文献依据，"
                    "请审阅候选配方产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    @staticmethod
    def material_demo_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "list_templates",
                        "args": {},
                        "id": "call-material-templates",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "render_experiment_plan",
                        "args": {
                            "template_id": "electrolyte_preparation",
                            "params": {
                                "formulation_name": "高镍三元电解液候选配方 A",
                                "components": [
                                    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                                ],
                                "process_params": {
                                    "temperature_c": 45,
                                    "water_content_ppm": 12,
                                    "mixing_time_min": 30,
                                },
                                "batch_size_g": 100,
                                "evidence_refs": ["P-1"],
                            },
                        },
                        "id": "call-material-render",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已按实验模板生成实验方案，包含章节、步骤与物料清单，"
                    "请审阅实验方案产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    @staticmethod
    def knowledge_demo_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_knowledge",
                        "args": {"query": "成膜添加剂", "top_k": 5},
                        "id": "call-knowledge-demo",
                    }
                ],
            ),
            AIMessage(content="已从知识库检索到相关文献依据，并整理了可追溯的原文位置。"),
        ]

    @staticmethod
    def demo_turns() -> list[AIMessage]:
        smiles = [f"C{i}" for i in range(25)]
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": smiles, "properties": ["mw", "logp"]},
                        "id": "call-demo",
                    }
                ],
            ),
            AIMessage(content="批量物性计算已按您的确认完成，常规范围内的结果已整理。"),
        ]

    def _build_llm_and_classifier(self) -> tuple[Any, Any]:
        if self._settings.fake_llm_script == "review_demo":
            return ScriptedToolModel(turns=self.demo_turns()), ScriptedReviewClassifier()
        if self._settings.fake_llm_script == "compound_demo":
            return ScriptedToolModel(turns=self.compound_demo_turns()), ScriptedReviewClassifier()
        if self._settings.fake_llm_script == "molecule_demo":
            return ScriptedToolModel(turns=self.molecule_demo_turns()), ScriptedReviewClassifier()
        if self._settings.fake_llm_script == "knowledge_demo":
            return ScriptedToolModel(turns=self.knowledge_demo_turns()), ScriptedReviewClassifier()
        if self._settings.fake_llm_script == "formulation_demo":
            return (
                ScriptedToolModel(turns=self.formulation_demo_turns()),
                ScriptedReviewClassifier(),
            )
        if self._settings.fake_llm_script == "material_demo":
            return (
                ScriptedToolModel(turns=self.material_demo_turns()),
                ScriptedReviewClassifier(),
            )
        provider = self._ensure_llm_provider()
        llm = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
        classifier = (
            LlmReviewClassifier(llm) if self._settings.review_classifier_enabled else None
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
                        timeout_seconds=self._settings.mcp_timeout_seconds,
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
            tools = {**self.demo_tools(), **mcp_registry.invokers()}
            rules = DeterministicReviewRules.default(skills, catalog)
            llm, classifier = self._build_llm_and_classifier()
            policy = ReviewPolicy(
                rules,
                classifier,
                max_calls_per_window=self._settings.review_call_rate_limit,
                window_seconds=self._settings.review_call_rate_window_seconds,
            )
            events = RedisEventWriter(self._settings.redis_url)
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

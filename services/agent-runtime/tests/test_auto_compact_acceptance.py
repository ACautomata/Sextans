from __future__ import annotations

import json
import math
import os
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from adapter.db.session.models import Session
from adapter.storage.archive import InMemoryRawObjectStore
from asgiref.sync import sync_to_async
from django.conf import settings as django_settings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from memory.config import Settings as MemorySettings
from memory.main import MemoryApplication
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.compaction.manual import ManualCompactionService
from runtime.app.compaction.model import CompactionConfig
from runtime.app.config import Settings
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.events import NullEventWriter
from runtime.app.execution.stack import ExecutionStack
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.hotnote.postgres import PostgresHotNoteReader
from runtime.app.llm import ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.metrics import RuntimeMetrics
from runtime.app.operations import InMemoryOperationStore
from runtime.app.projection_store import (
    PostgresArchiveContentReader,
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
    PostgresSessionExistenceLookup,
)
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from runtime.app.tools import ToolContext, ToolInvoker
from sextans.common import InternalToken
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    OperationWakeup,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)
from test_collaboration_mcp import LiveHttpService
from testsupport.rbac_fixtures import tenants, users

from services.control_plane_test_database import ControlPlaneTestDatabase

LEDGER_UPDATE_OLD = "固化温度不得超过 60 度。"
LEDGER_UPDATE_NEW = "固化温度上限调整为 85 度。"

# Ten distinct slots whose latest values must survive compaction verbatim.
LEDGER_SLOTS: tuple[tuple[str, str, str], ...] = (
    ("固化温度", "固化温度上限调整为 85 度。", "85 度"),
    ("溶剂体系", "溶剂体系只允许使用水溶剂。", "水溶剂"),
    ("干燥时间", "干燥时间必须控制在 45 分钟。", "45 分钟"),
    ("盐雾时间", "盐雾时长不得低于 720 小时。", "720 小时"),
    ("涂层厚度", "涂层厚度上限为 120 微米。", "120 微米"),
    ("搅拌转速", "搅拌转速至少达到 300 转。", "300 转"),
    ("研发目标", "研发目标：通过 1000 小时盐雾测试。", "1000 小时盐雾测试"),
    ("底漆配比", "已确认结论：底漆与面漆配比定为 2:1。", "2:1"),
    ("阻燃剂", "阻燃剂禁止添加卤素成分。", "卤素成分"),
    ("储存温度", "储存温度必须保持在 5 度以下。", "5 度以下"),
)

EVIDENCE_PROBES: tuple[tuple[str, str], ...] = (
    ("检测记录：批次 LOT-992 的实测含水率为 13.7%，平行样偏差为 0.08%。", "LOT-992"),
    ("文献实测：参比涂层经 200 小时紫外老化后光泽保持率为 81.6%。", "81.6%"),
    ("测试记录：批次 LOT-207 的拉伸强度实测值为 18.4 MPa。", "LOT-207"),
    ("检测结果：样品 S-118 的涂层附着力实测为 4.2 MPa。", "S-118"),
    ("标定记录：仪器零点漂移读数为 0.03 mV。", "0.03 mV"),
    ("实测结果：样品 B-47 的闭孔率为 93.5%。", "B-47"),
    ("测试记录：配方 F-308 的凝胶时间为 26.5 min。", "F-308"),
    ("实测值：试片 P-66 的耐盐雾等级达到 9.5 级。", "P-66"),
    ("检测结果：批次 K-551 的固含量实测为 42.8%。", "K-551"),
    ("实测数据：试样 T-73 的导热系数为 0.029 W/(m·K)。", "T-73"),
)

HOT_NOTE_GOAL_V1 = "验证低温固化替代路线与批次追溯链"
HOT_NOTE_GOAL_V2 = "转入中试验证并核对耐候目标"


class AcceptanceObjectStore:
    def __init__(self) -> None:
        self.inner = InMemoryRawObjectStore()

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        self.inner.put(key, data, content_type)

    async def get(self, key: str) -> bytes:
        return self.inner.get(key)

    async def promote(self, staging_key: str, final_key: str) -> None:
        self.inner.promote(staging_key, final_key)

    async def discard_staging(self, key: str) -> bool:
        self.inner.discard_staging(key)
        return True

    async def list_keys(self, prefix: str) -> list[str]:
        return self.inner.list_keys(prefix)


class FaultInjectableProjectionRepo:
    """Wraps the real Postgres projection repository with fault toggles."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.fail_methods: set[str] = set()

    def _check(self, method: str) -> None:
        if method in self.fail_methods:
            raise ConnectionError(f"injected pg projection failure in {method}")

    async def save_candidate(self, projection: Any, slots: Any) -> Any:
        self._check("save_candidate")
        return await self.inner.save_candidate(projection, slots)

    async def get_projection(self, projection_id: UUID) -> Any:
        self._check("get_projection")
        return await self.inner.get_projection(projection_id)

    async def get_active(self, thread_id: str) -> Any:
        self._check("get_active")
        return await self.inner.get_active(thread_id)

    async def activate(self, thread_id: str, projection_id: UUID) -> None:
        self._check("activate")
        await self.inner.activate(thread_id, projection_id)


    async def restore_previous_active(
        self,
        thread_id: str,
        projection_id,
        previous,
    ) -> None:
        await self.inner.restore_previous_active(thread_id, projection_id, previous)

    async def list_projections(self, thread_id: str) -> list[Any]:
        self._check("list_projections")
        return await self.inner.list_projections(thread_id)

    async def slots_for(self, projection_id: UUID) -> Any:
        self._check("slots_for")
        return await self.inner.slots_for(projection_id)

    async def load_circuit(self, thread_id: str) -> Any:
        self._check("load_circuit")
        return await self.inner.load_circuit(thread_id)

    async def save_circuit(self, circuit: Any) -> None:
        self._check("save_circuit")
        await self.inner.save_circuit(circuit)


class SafeFillerTool:
    """Produces deterministic zero-score filler with one buried evidence probe."""

    def __init__(self, probes: tuple[tuple[str, str], ...], inject_probes: bool = True) -> None:
        self.probes = probes if inject_probes else ()
        self.inject_probes = inject_probes
        self.calls = 0

    def filler_sentences(self, offset: int, count: int) -> str:
        return "".join(
            f"第{offset + index}号工序的台面器皿整理与设备外观巡检记录已归档备查。"
            for index in range(count)
        )

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        index = self.calls
        self.calls += 1
        prefix = self.filler_sentences(index * 500 + 10, 95)
        suffix = self.filler_sentences(index * 500 + 900, 115)
        probe = self.probes[index][0] if index < len(self.probes) else ""
        report = f"{prefix}{probe}{suffix}"
        return {
            "ok": True,
            "report": report,
            "sequence_tag": f"report-{index}",
            "item_count": len(probe),
        }


class PendingPropertiesTool:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        self.calls += 1
        return {
            "ok": True,
            "pending": True,
            "operation_id": f"op-{context.tool_call_id}",
            "correlation_id": context.tool_call_id,
        }


class RecordingMcpInvoker:
    def __init__(
        self, name: str, inner: ToolInvoker, log: list[tuple[str, dict[str, Any]]]
    ) -> None:
        self.name = name
        self.inner = inner
        self.log = log

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        result = await self.inner.invoke(args, context)
        self.log.append((self.name, result))
        return result


class ModelScript:
    """FIFO script of AIMessage or callable builders; records every model prompt."""

    def __init__(self, default_text: str = "已收到并继续跟进当前约束。") -> None:
        self.turns: list[Any] = []
        self.seen: list[list[BaseMessage]] = []
        self.default_text = default_text

    def enqueue(self, *items: Any) -> None:
        self.turns.extend(items)

    def tool_turn(self, name: str, args: dict[str, Any], call_id: str) -> AIMessage:
        return AIMessage(
            content="",
            tool_calls=[{"name": name, "args": args, "id": call_id}],
        )

    def next_message(
        self, messages: list[BaseMessage], index: int, thread_id: str
    ) -> AIMessage:
        self.seen.append(list(messages))
        if self.turns:
            item = self.turns.pop(0)
            message = item(messages, thread_id) if callable(item) else item
        else:
            message = AIMessage(content=self.default_text)
        return message.model_copy(update={"id": f"acc-ai-{len(self.seen)}-{uuid4().hex[:6]}"})

    def build_model(self) -> BaseChatModel:
        return ScriptedToolModel(turn_builder=self.next_message)


class SessionOrmSeeder:
    def create_user(self) -> Any:
        tenant = tenants.create()
        return users.create(tenant=tenant, role="member", password="secret")

    def create_session(self, task_id: UUID, tenant_id: UUID, user_id: UUID) -> None:
        now = datetime.now(UTC)
        Session.objects.using("session").create(
            id=task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            kind="research_task",
            status="active",
            title="自动压缩端到端验收",
            created_at=now,
            updated_at=now,
        )


class PromptContractChecks:
    def __init__(self, budget: ContextBudget, max_tokens: int) -> None:
        self.budget = budget
        self.max_tokens = max_tokens

    def derived_messages(self, prompt: list[BaseMessage]) -> list[BaseMessage]:
        return [m for m in prompt if m.additional_kwargs.get("derived_context")]

    def derived_text(self, prompt: list[BaseMessage]) -> str:
        return "\n".join(str(m.content) for m in self.derived_messages(prompt))

    def assert_pairs_complete(self, prompt: list[BaseMessage]) -> None:
        open_ids: set[str] = set()
        seen_call_ids: set[str] = set()
        for message in prompt:
            if isinstance(message, AIMessage) and message.tool_calls:
                for call in message.tool_calls:
                    call_id = str(call.get("id"))
                    assert call_id not in seen_call_ids, f"duplicate tool call id {call_id}"
                    seen_call_ids.add(call_id)
                    open_ids.add(call_id)
            elif isinstance(message, ToolMessage):
                assert message.tool_call_id in open_ids, (
                    f"orphan tool message {message.tool_call_id}"
                )
                open_ids.remove(str(message.tool_call_id))
        assert not open_ids, f"unanswered tool calls in model prompt: {sorted(open_ids)}"

    def prompt_tokens(self, prompt: list[BaseMessage], schemas: list[dict[str, Any]]) -> int:
        system_text = "".join(
            str(m.content) for m in prompt if isinstance(m, SystemMessage)
        )
        body = [m for m in prompt if not isinstance(m, SystemMessage)]
        return (
            self.budget.message_overhead_tokens
            + self.budget.estimate_text(system_text)
            + self.budget.estimate_text(json.dumps(schemas, ensure_ascii=False, default=str))
            + sum(self.budget.estimate_message(m) for m in body)
        )

    def assert_prompts_bounded_and_paired(
        self, prompts: list[list[BaseMessage]], schemas: list[dict[str, Any]]
    ) -> None:
        for prompt in prompts:
            self.assert_pairs_complete(prompt)
            tokens = self.prompt_tokens(prompt, schemas)
            assert tokens <= self.max_tokens, f"prompt overflow {tokens} > {self.max_tokens}"


class CheckpointWatch:
    def __init__(self) -> None:
        self.signatures: list[tuple[str, str, str]] = []

    @staticmethod
    def signature(message: BaseMessage) -> tuple[str, str, str]:
        return (
            type(message).__name__,
            str(message.id),
            json.dumps(message.content, ensure_ascii=False, default=str),
        )

    def observe(self, messages: list[BaseMessage]) -> None:
        current = [self.signature(m) for m in messages]
        assert len(current) >= len(self.signatures)
        assert current[: len(self.signatures)] == self.signatures, (
            "checkpoint messages were rewritten or truncated"
        )
        for message in messages:
            assert not message.additional_kwargs.get("derived_context")
            assert "<derived_context" not in str(message.content)
        self.signatures = current


class PrometheusText:
    def samples(self, text: str, metric: str) -> list[tuple[dict[str, str], float]]:
        found: list[tuple[dict[str, str], float]] = []
        prefix = metric + "{"
        for line in text.splitlines():
            if line.startswith("#") or not (
                line.startswith(metric + " ") or line.startswith(prefix)
            ):
                continue
            labels_part = ""
            if "{" in line:
                labels_part = line[line.index("{") + 1 : line.rindex("}")]
            value_part = line[line.rindex("}") + 1 :] if "{" in line else line[len(metric) :]
            labels = dict(re.findall(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"', labels_part))
            value = float(value_part.strip().split()[0])
            found.append((labels, value))
        return found

    def total_matching(self, text: str, metric: str, match: dict[str, str]) -> float:
        total = 0.0
        for labels, value in self.samples(text, metric):
            if all(labels.get(key) == expected for key, expected in match.items()):
                total += value
        return total

    def assert_low_cardinality(self, text: str, prefix: str) -> None:
        forbidden = {"session_id", "thread_id", "projection_id", "record_id", "raw_record_id"}
        lines = [
            line
            for line in text.splitlines()
            if not line.startswith("#") and line.startswith(prefix)
        ]
        assert lines, f"no metric lines found for {prefix}"
        for line in lines:
            labels = line[line.index("{") + 1 : line.rindex("}")] if "{" in line else ""
            for key in forbidden:
                assert f'{key}="' not in labels


class PgRig:
    """One full ReActGraph/RunOrchestrator + Postgres + live Memory MCP stack."""

    def __init__(self, pools: dict[str, Any], meta: dict[str, Any]) -> None:
        self.pools = pools
        self.meta = meta
        self.archive: PostgresArchiveRecorder
        self.repo: FaultInjectableProjectionRepo
        self.execution: ExecutionStack
        self.orchestrator: RunOrchestrator
        self.script = ModelScript()
        self.budget: ContextBudget
        self.runtime_app: RuntimeApplication
        self.mcp_outputs: list[tuple[str, dict[str, Any]]] = []

    @property
    def session_id(self) -> UUID:
        return self.meta["session_id"]

    @property
    def tenant_id(self) -> UUID:
        return self.meta["tenant_id"]

    @property
    def user_id(self) -> UUID:
        return self.meta["user_id"]

    @property
    def checks(self) -> PromptContractChecks:
        return self.meta["checks"]

    def last_mcp(self, name: str) -> dict[str, Any]:
        matches = [payload for tool, payload in self.mcp_outputs if tool == name]
        assert matches, f"no MCP invocation recorded for {name}"
        return matches[-1]

    def run_request(
        self,
        seq: int,
        text: str | None,
        *,
        review_mode: ReviewMode = ReviewMode.AUTO,
        active_skills: list[str] | None = None,
        tag: str | None = None,
        session_id: UUID | None = None,
    ) -> RuntimeRunRequest:
        suffix = tag or uuid4().hex[:8]
        return RuntimeRunRequest(
            session_id=session_id or self.session_id,
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            session_kind="research_task",
            message=(
                RuntimeMessage(
                    id=uuid4(),
                    seq=seq,
                    content=[{"type": "text", "text": text}],
                )
                if text is not None
                else None
            ),
            request_id=f"req-acc-{suffix}",
            review_mode=review_mode,
            active_skills=list(
                self.meta["active_skills"] if active_skills is None else active_skills
            ),
            allowed_tools=list(self.meta["catalog_names"]),
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
            max_tool_calls=200,
        )

    async def run_turn(
        self,
        text: str,
        *,
        review_mode: ReviewMode = ReviewMode.AUTO,
        tag: str | None = None,
        session_id: UUID | None = None,
    ) -> Any:
        suffix = tag or uuid4().hex[:8]
        target_session = session_id or self.session_id
        request = self.run_request(
            int(self.budget.estimate_text(text)),
            text,
            review_mode=review_mode,
            tag=suffix,
            session_id=target_session,
        )
        await self.orchestrator.run(request, f"run-acc-{suffix}")
        return await self.orchestrator.checkpoint_for(target_session)

    async def compact_http(
        self, focus: str, request_tag: str, session_id: UUID | None = None
    ) -> dict[str, Any]:
        target_session = session_id or self.session_id
        settings: Settings = self.meta["runtime_settings"]
        token = InternalToken.issue(
            secret=settings.internal_jwt_secret,
            tenant_id=str(self.tenant_id),
            user_id=str(self.user_id),
            request_id=f"req-http-{request_tag}",
            scope="runtime:compact",
            actor_kind="main_assistant",
            actor_id="main",
            session_id=str(target_session),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.runtime_app.app),
            base_url="http://runtime",
        ) as client:
            response = await client.post(
                f"/internal/sessions/{target_session}/compact",
                json={
                    "session_id": str(target_session),
                    "tenant_id": str(self.tenant_id),
                    "user_id": str(self.user_id),
                    "request_id": f"req-http-{request_tag}",
                    "focus": focus,
                },
                headers={"Authorization": f"Bearer {token}"},
            )
        assert response.status_code == 200, response.text
        return dict(response.json())

    async def runtime_metrics_text(self) -> str:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.runtime_app.app),
            base_url="http://runtime",
        ) as client:
            response = await client.get("/metrics")
        assert response.status_code == 200
        return response.text

    async def memory_metrics_text(self) -> str:
        live: LiveHttpService | None = self.meta.get("memory_live")
        assert live is not None
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{live.base_url}/metrics")
        assert response.status_code == 200
        return response.text

    async def archive_records(
        self, kind: str | None = None, session_id: UUID | None = None
    ) -> list[Any]:
        records = await self.archive.list_records(session_id or self.session_id)
        if kind is None:
            return records
        return [record for record in records if record.kind == kind]

    async def close(self) -> None:
        live: LiveHttpService | None = self.meta.get("memory_live")
        if live is not None:
            await live.stop()
        for key in ("cp_pool", "archive_pool"):
            pool = self.pools.get(key)
            if pool is not None:
                await pool.close()


class RigFactory:
    def __init__(self, test_db_url: str, host: str, port: str, dbname: str) -> None:
        self.test_db_url = test_db_url
        self.host = host
        self.port = port
        self.dbname = dbname
        self.rigs: list[PgRig] = []

    def base_dsn(self, schema: str) -> str:
        env_settings = Settings.from_env()
        settings = replace(env_settings, database_url=self.test_db_url)
        return settings.conninfo(schema)

    async def build(
        self,
        *,
        catalog_names: tuple[str, ...],
        max_tokens: int = 14000,
        max_result_chars: int = 1200,
        active_skills: tuple[str, ...] = (),
        inject_probes: bool = True,
        with_memory: bool = True,
        with_db_session: bool = True,
        retention_max_chars: int | None = None,
    ) -> PgRig:
        cp_pool = AsyncConnectionPool(
            self.base_dsn("runtime_checkpoint"),
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        )
        archive_pool = AsyncConnectionPool(
            self.base_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await cp_pool.open()
        await archive_pool.open()
        async with cp_pool.connection() as conn:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")

        checkpointer = AsyncPostgresSaver(cp_pool)
        await checkpointer.setup()
        repo = FaultInjectableProjectionRepo(PostgresProjectionRepository(cp_pool))
        await repo.inner.setup()
        objects = AcceptanceObjectStore()
        recorder = PostgresArchiveRecorder(archive_pool, objects)

        secret = str(django_settings.INTERNAL_JWT_SECRET)
        runtime_settings = replace(
            Settings.from_env(),
            database_url=self.test_db_url,
            internal_jwt_secret=secret,
            review_classifier_enabled=False,
            presentation_classifier_enabled=False,
        )
        full_catalog = ToolCatalog.default()
        catalog = ToolCatalog([full_catalog.get(name) for name in catalog_names])
        skills = SkillRegistry.default()
        budget = ContextBudget(max_tokens=max_tokens, tool_output_max_chars=12000)
        retention = ToolResultRetention(
            max_result_chars=retention_max_chars or max_result_chars,
            max_session_chars=5_000_000,
        )

        filler = SafeFillerTool(EVIDENCE_PROBES, inject_probes=inject_probes)
        pending_tool = PendingPropertiesTool()
        tools: dict[str, Any] = {}
        if "search_compounds" in catalog_names:
            tools["search_compounds"] = filler
        if "compute_properties" in catalog_names:
            tools["compute_properties"] = pending_tool

        session_id = uuid4()
        tenant_id = uuid4()
        user_id = uuid4()
        memory_live: LiveHttpService | None = None
        if with_db_session:
            seeder = SessionOrmSeeder()
            member = await sync_to_async(
                seeder.create_user, thread_sensitive=True
            )()
            tenant_id = member.tenant_id
            user_id = member.id
            await sync_to_async(seeder.create_session, thread_sensitive=True)(
                session_id, tenant_id, user_id
            )

        if with_memory:
            memory_url = (
                f"postgresql://{ControlPlaneTestDatabase.memory_role}:"
                f"{ControlPlaneTestDatabase.memory_role_password}@"
                f"{self.host}:{self.port}/{self.dbname}"
            )
            memory_app = MemoryApplication(
                MemorySettings(
                    database_url=memory_url,
                    internal_jwt_secret=secret,
                    archive_search_mode="bigram",
                )
            )
            memory_live = LiveHttpService(memory_app.app, lifespan="on")
            await memory_live.start()
            mcp_client = McpToolClient(
                McpServerConfig(
                    name="memory",
                    url=f"{memory_live.base_url}/mcp",
                    scope="mcp:memory",
                    timeout_seconds=20.0,
                    max_retries=0,
                ),
                secret,
            )
            discovered = await McpToolRegistry([mcp_client], catalog).discover()

        rig = PgRig(
            pools={"cp_pool": cp_pool, "archive_pool": archive_pool},
            meta={
                "session_id": session_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "active_skills": active_skills,
                "catalog_names": catalog_names,
                "runtime_settings": runtime_settings,
                "memory_live": memory_live,
                "checks": PromptContractChecks(budget, max_tokens),
            },
        )
        rig.archive = recorder
        rig.repo = repo
        rig.budget = budget
        rig.meta["filler"] = filler
        rig.meta["pending"] = pending_tool

        if with_memory:
            for name, mcp_tool in discovered.items():
                tools[name] = RecordingMcpInvoker(name, mcp_tool, rig.mcp_outputs)

        model = rig.script.build_model()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        events = NullEventWriter()
        operations = InMemoryOperationStore()
        execution = ExecutionStack(
            llm=model,
            tools=tools,
            skills=skills,
            catalog=catalog,
            policy=policy,
            events=events,
            operations=operations,
            archive=recorder,
            declarations=None,
            tool_timeout_seconds=25.0,
            context_budget=budget,
            tool_result_retention=retention,
            compaction_config=CompactionConfig(
                trigger_fraction=0.70,
                tail_fraction=0.20,
                sync_p95_target_ms=500,
                failure_threshold=3,
            ),
            projection_repository=repo,
            archive_sequence_lookup=PostgresArchiveSequenceLookup(archive_pool),
            archive_content_reader=PostgresArchiveContentReader(archive_pool, objects),
            hot_note_reader=PostgresHotNoteReader(archive_pool) if with_memory else None,
        )
        compiled = ReActGraph(
            model,
            tools=tools,
            checkpointer=checkpointer,
            execution=execution,
            archive=recorder,
        ).compile()
        orchestrator = RunOrchestrator(
            compiled,
            events,
            idempotency=InMemoryIdempotencyStore(),
            skills=skills,
            operations=operations,
            archive=recorder,
        )
        manual_service = ManualCompactionService(
            compactor=execution.compactor,
            checkpoints=orchestrator,
            prompts=execution.context_assembly,
            sessions=PostgresSessionExistenceLookup(archive_pool),
        )
        runtime_app = RuntimeApplication(settings=runtime_settings)
        runtime_app._orchestrator = orchestrator
        runtime_app._manual_compaction = manual_service

        rig.execution = execution
        rig.orchestrator = orchestrator
        rig.runtime_app = runtime_app
        self.rigs.append(rig)
        return rig

    async def close_all(self) -> None:
        for rig in self.rigs:
            await rig.close()


class AcceptanceFixtures:
    @pytest.fixture
    async def rig_factory(self) -> Any:
        user = os.environ.get("POSTGRES_USER", "postgres")
        password = os.environ.get("POSTGRES_PASSWORD", "postgres")
        host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
        port = os.environ.get("POSTGRES_PORT", "5432")
        dbname = os.environ["POSTGRES_TEST_DB"]
        test_db_url = f"postgresql://{user}:{password}@{host}:{port}/{dbname}"
        factory = RigFactory(test_db_url, host, port, dbname)
        try:
            yield factory
        finally:
            await factory.close_all()


_fixtures = AcceptanceFixtures()
rig_factory = _fixtures.rig_factory


class TestLongSessionChainAcceptance:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_end_to_end_chain_on_real_postgres_and_live_memory_mcp(
        self, rig_factory: RigFactory
    ) -> None:
        RuntimeMetrics.reset()
        rig = await rig_factory.build(
            catalog_names=(
                "search_compounds",
                "compute_properties",
                "memory_hot_note_update",
                "memory_hot_note_read",
                "memory_archive_search",
                "memory_archive_read",
                "memory_archive_window",
                "memory_archive_query",
            ),
            max_tokens=15000,
            max_result_chars=1200,
            active_skills=(),
        )
        sid = rig.session_id
        thread_id = str(sid)
        watch = CheckpointWatch()
        checks: PromptContractChecks = rig.checks
        filler: SafeFillerTool = rig.meta["filler"]

        # 0. Initial opening (neutral, never overwritten by superseded values).
        opening_calls = len(rig.script.seen)
        await rig.run_turn("涂层耐候配方长期验证任务启动。", tag="open")
        assert len(rig.script.seen) - opening_calls == 1
        watch.observe((await rig.orchestrator.checkpoint_for(sid)).values["messages"])

        # 1. Agent writes hot note v1 through MCP; L0 block injected read-only next turn.
        hot_v1 = {
            "goal": HOT_NOTE_GOAL_V1,
            "hotspots": ["低温固化路线对比", "盐雾老化样本组"],
            "retrieval_manual": "按 evidence 条目中的 raw_record_id 回查原始工具结果",
        }
        rig.script.enqueue(
            rig.script.tool_turn(
                "memory_hot_note_update",
                {"session_id": str(sid), "expected_version": 0, "content": hot_v1},
                "call-hot-v1",
            ),
            AIMessage(content="热点笔记已记录第一版。"),
        )
        before_hot = len(rig.script.seen)
        await rig.run_turn("请把当前研发方向记入热点笔记。", tag="hot-v1")
        assert len(rig.script.seen) - before_hot == 2
        v1_prompt = rig.script.seen[-1]
        assert HOT_NOTE_GOAL_V1 in str(v1_prompt[0].content)
        assert '<hot_note_l0 version="1"' in str(v1_prompt[0].content)

        # 2. Buried evidence tool calls and constraints in a single tool-loop run (auto compaction).
        rig.script.enqueue(
            *[
                rig.script.tool_turn(
                    "search_compounds",
                    {"query": "无卤阻燃环氧配方筛选"},
                    f"call-loop-t2-{index}",
                )
                for index in range(7)
            ],
            AIMessage(content="第一轮七组检索已完成。"),
        )
        before_loop = len(rig.script.seen)
        await rig.run_turn(LEDGER_UPDATE_OLD, tag="loop-1")
        assert len(rig.script.seen) - before_loop == 8
        loop_compacted = await rig.archive_records("context.compacted")
        assert len(loop_compacted) >= 1
        assert any(
            any(checks.derived_messages(prompt)) for prompt in rig.script.seen[-8:]
        )
        watch.observe((await rig.orchestrator.checkpoint_for(sid)).values["messages"])

        # More constraints and buried probes in subsequent tool-loop turns.
        rig.script.enqueue(
            *[
                rig.script.tool_turn(
                    "search_compounds",
                    {"query": "耐盐雾涂层配比文献"},
                    f"call-loop-t3-{index}",
                )
                for index in range(5)
            ],
            AIMessage(content="第二轮文献与实验检索完成。"),
        )
        batch_2 = "溶剂体系只允许使用水溶剂。干燥时间必须控制在 45 分钟。"
        await rig.run_turn(batch_2, tag="loop-2")

        rig.script.enqueue(
            *[
                rig.script.tool_turn(
                    "search_compounds",
                    {"query": "涂层厚度与附着力实测报告"},
                    f"call-loop-t4-{index}",
                )
                for index in range(5)
            ],
            AIMessage(content="第三轮实测报告核对完成。"),
        )
        batch_3 = (
            f"{LEDGER_UPDATE_NEW}盐雾时长不得低于 720 小时。"
            "涂层厚度上限为 120 微米。搅拌转速至少达到 300 转。"
        )
        await rig.run_turn(batch_3, tag="loop-3")

        rig.script.enqueue(
            *[
                rig.script.tool_turn(
                    "search_compounds",
                    {"query": "封闭孔率与导热系数标定"},
                    f"call-loop-t5-{index}",
                )
                for index in range(5)
            ],
            AIMessage(content="第四轮补充参数检索完成。"),
        )
        batch_4 = (
            "阻燃剂禁止添加卤素成分。储存温度必须保持在 5 度以下。"
            "已确认结论：底漆与面漆配比定为 2:1。研发目标：通过 1000 小时盐雾测试。"
        )
        await rig.run_turn(batch_4, tag="loop-4")

        rig.script.enqueue(
            *[
                rig.script.tool_turn(
                    "search_compounds",
                    {"query": f"常规背景工序整理-{index}"},
                    f"call-loop-t5b-{index}",
                )
                for index in range(5)
            ],
            AIMessage(content="背景工序整理完成。"),
        )
        await rig.run_turn("继续整理常规背景参数与工序状态。", tag="loop-4-flush")
        watch.observe((await rig.orchestrator.checkpoint_for(sid)).values["messages"])

        final_prompt = rig.script.seen[-1]
        assert len(checks.derived_messages(final_prompt)) == 1
        derived_text = checks.derived_text(final_prompt)
        ledger_section = derived_text.split("## 约束台账")[1].split("## 证据摘录")[0]
        for _label, _source, marker in LEDGER_SLOTS:
            assert marker in ledger_section, f"missing constraint marker {marker}"
        assert "60 度" not in ledger_section
        for _excerpt, marker in EVIDENCE_PROBES:
            assert marker in derived_text, f"missing buried evidence {marker}"

        checkpoint_now = await rig.orchestrator.checkpoint_for(sid)
        tool_texts = [
            str(m.content) for m in checkpoint_now.values["messages"] if isinstance(m, ToolMessage)
        ]
        assert not any("LOT-992" in text for text in tool_texts), (
            "buried evidence should be beyond checkpoint tool retention"
        )
        active = await rig.repo.get_active(thread_id)
        assert active is not None
        assert active.algorithm_version == "context-projection-v2"

        citation_line = next(
            line for line in derived_text.splitlines() if "LOT-992" in line
        )
        citation_match = re.search(
            r"raw_record_id=([0-9a-fA-F-]{36}), sequence=(\d+)", citation_line
        )
        assert citation_match is not None
        cited_record_id = citation_match.group(1)
        cited_sequence = int(citation_match.group(2))

        # 3. Model-driven archive search/read/window/query through live MCP, using citation.
        def read_from_citation(messages: list[BaseMessage], thread: str) -> AIMessage:
            text = "\n".join(str(m.content) for m in messages)
            match = re.search(
                r"LOT-992[^\n]*raw_record_id=([0-9a-fA-F-]{36}), sequence=(\d+)",
                text,
            )
            assert match is not None, "model prompt must expose evidence raw_record_id citation"
            return rig.script.tool_turn(
                "memory_archive_read",
                {
                    "session_id": thread,
                    "record_id": match.group(1),
                    "byte_limit": 262144,
                },
                "call-archive-read-cited",
            )

        rig.script.enqueue(
            rig.script.tool_turn(
                "memory_archive_search",
                {
                    "session_id": str(sid),
                    "query": "含水率",
                    "row_limit": 5,
                    "byte_limit": 32768,
                    "snippet_chars": 300,
                },
                "call-archive-search",
            ),
            read_from_citation,
            rig.script.tool_turn(
                "memory_archive_window",
                {
                    "session_id": str(sid),
                    "start_sequence": max(1, cited_sequence - 3),
                    "end_sequence": cited_sequence + 3,
                    "row_limit": 20,
                    "byte_limit": 131072,
                    "snippet_chars": 400,
                },
                "call-archive-window",
            ),
            rig.script.tool_turn(
                "memory_archive_query",
                {
                    "session_id": str(sid),
                    "sql": (
                        "SELECT record_id, sequence, kind FROM canonical_archive "
                        f"WHERE sequence >= {max(1, cited_sequence - 50)} "
                        "ORDER BY sequence ASC"
                    ),
                    "row_limit": 100,
                    "byte_limit": 65536,
                },
                "call-archive-sql",
            ),
            AIMessage(content="已按引用回查原始档案并核对证据。"),
        )
        before_retrieval = len(rig.script.seen)
        await rig.run_turn("请按证据引用回查原始检测记录。", tag="retrieve")
        assert len(rig.script.seen) - before_retrieval == 5

        search_out = rig.last_mcp("memory_archive_search")
        assert search_out["ok"] is True
        assert search_out["row_count"] >= 1
        assert search_out["bytes_returned"] > 0
        assert search_out["untrusted"] is True
        assert search_out["provenance"] == "raw_fact"
        assert all(item["kind"] != "model.request" for item in search_out["results"])
        assert any("13.7%" in item["snippet"] for item in search_out["results"])

        read_out = rig.last_mcp("memory_archive_read")
        assert read_out["ok"] is True and read_out["row_count"] == 1
        assert read_out["untrusted"] is True and read_out["provenance"] == "raw_fact"
        assert read_out["record"]["record_id"] == cited_record_id
        assert read_out["record"]["sequence"] == cited_sequence
        assert read_out["record"]["kind"] == "tool.result"
        assert "LOT-992" in read_out["record"]["snippet"]
        assert "13.7%" in read_out["record"]["snippet"]
        assert isinstance(json.loads(read_out["record"]["snippet"]), dict)

        window_out = rig.last_mcp("memory_archive_window")
        assert window_out["ok"] is True and window_out["row_count"] >= 1
        assert window_out["bytes_returned"] > 0 and window_out["untrusted"] is True
        assert all(item["kind"] != "model.request" for item in window_out["results"])
        assert cited_sequence in [item["sequence"] for item in window_out["results"]]

        sql_out = rig.last_mcp("memory_archive_query")
        assert sql_out["ok"] is True and sql_out["row_count"] >= 1
        assert sql_out["bytes_returned"] > 0 and sql_out["untrusted"] is True
        assert sql_out["provenance"] == "raw_fact"
        assert all(row["kind"] != "model.request" for row in sql_out["rows"])
        assert cited_record_id in [str(row["record_id"]) for row in sql_out["rows"]]

        # 4. Hot note v2 and system read-only invariants.
        hot_v2 = {
            "goal": HOT_NOTE_GOAL_V2,
            "hotspots": ["中试放大参数窗口", "批次追溯回查"],
            "retrieval_manual": "先检索再按 record_id 精读原文",
        }
        rig.script.enqueue(
            rig.script.tool_turn(
                "memory_hot_note_update",
                {"session_id": str(sid), "expected_version": 1, "content": hot_v2},
                "call-hot-v2",
            ),
            AIMessage(content="热点笔记已更新到第二版。"),
        )
        before_hot_v2 = len(rig.script.seen)
        await rig.run_turn("研发进入中试阶段，请更新热点笔记。", tag="hot-v2")
        assert len(rig.script.seen) - before_hot_v2 == 2
        v2_system = str(rig.script.seen[-1][0].content)
        assert '<hot_note_l0 version="2"' in v2_system
        assert HOT_NOTE_GOAL_V2 in v2_system

        archive_pool = rig.pools["archive_pool"]
        async with archive_pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT version, content, content_sha256 FROM mcp_memory.hot_note_current "
                "WHERE tenant_id = %s AND session_id = %s",
                (rig.tenant_id, sid),
            )
            note_row = await cursor.fetchone()
        assert note_row is not None and int(note_row[0]) == 2
        note_content = json.loads(note_row[1]) if isinstance(note_row[1], str) else note_row[1]
        assert note_content["goal"] == HOT_NOTE_GOAL_V2
        note_sha_before = str(note_row[2])

        # 5. Manual compaction via internal HTTP control plane on a session with
        # uncovered history below the auto threshold (shared algorithm, zero LLM).
        seeder = SessionOrmSeeder()
        sid_manual = uuid4()
        await sync_to_async(seeder.create_session, thread_sensitive=True)(
            sid_manual, rig.tenant_id, rig.user_id
        )
        thread_manual = str(sid_manual)
        for index in range(6):
            await rig.run_turn(
                f"补充常规实验背景说明第{index}段。" + "细" * 650,
                session_id=sid_manual,
                tag=f"manual-seed-{index}",
            )
        watch_manual = CheckpointWatch()
        watch_manual.observe(
            (await rig.orchestrator.checkpoint_for(sid_manual)).values["messages"]
        )
        assert not await rig.archive_records("context.compacted", session_id=sid_manual)

        checkpoint_before_manual = [
            CheckpointWatch.signature(m)
            for m in (await rig.orchestrator.checkpoint_for(sid_manual)).values["messages"]
        ]
        calls_before_manual = len(rig.script.seen)
        manual_body = await rig.compact_http(
            "聚焦固化与盐雾约束证据", "manual-1", session_id=sid_manual
        )
        assert manual_body["compacted"] is True, manual_body
        assert manual_body["trigger_source"] == "manual"
        assert manual_body["focus"] == "聚焦固化与盐雾约束证据"
        assert manual_body["algorithm_version"] == "context-projection-v2"
        assert manual_body["fallback_view"] is None
        assert manual_body["from_seq"] <= manual_body["to_seq"]
        assert len(rig.script.seen) == calls_before_manual

        active_manual = await rig.repo.get_active(thread_manual)
        assert active_manual is not None
        assert str(active_manual.projection_id) == manual_body["projection_id"]
        assert active_manual.trigger_source == "manual"
        compacted_records = await rig.archive_records(
            "context.compacted", session_id=sid_manual
        )
        last_compacted = compacted_records[-1]
        assert last_compacted.payload["trigger_source"] == "manual"
        assert last_compacted.payload["focus"] == "聚焦固化与盐雾约束证据"
        assert last_compacted.payload["from_fallback"] is False
        assert last_compacted.payload["sync_p95_target_ms"] == 500
        assert last_compacted.payload["duration_ms"] >= 0
        tokens_b = last_compacted.payload["tokens_before"]
        tokens_a = last_compacted.payload["tokens_after"]
        assert tokens_b > tokens_a > 0
        assert last_compacted.payload["compression_ratio"] == pytest.approx(
            tokens_a / tokens_b, rel=1e-5
        )

        checkpoint_after_manual = [
            CheckpointWatch.signature(m)
            for m in (await rig.orchestrator.checkpoint_for(sid_manual)).values["messages"]
        ]
        assert checkpoint_after_manual == checkpoint_before_manual
        assert await rig.repo.get_active(thread_id) is not None

        # 6. Failure fallback to previous projection: turn still completes, audited, no LLM extra.
        repo = rig.repo
        repo.fail_methods.add("save_candidate")
        rig.script.enqueue(
            *[
                rig.script.tool_turn(
                    "search_compounds",
                    {"query": f"故障注入期间检索-{index}"},
                    f"call-fault-{index}",
                )
                for index in range(6)
            ],
            AIMessage(content="故障期间依靠既有投影继续完成回答。"),
        )
        before_fault = len(rig.script.seen)
        fault_snapshot = await rig.run_turn("继续推进下一轮配方核对。", tag="fault")
        assert len(rig.script.seen) - before_fault == 7
        assert not fault_snapshot.interrupts
        failed_records = await rig.archive_records("context.compaction.failed")
        assert failed_records
        fault_payloads = [record.payload for record in failed_records]
        assert any(
            payload["fallback_view"] == "previous_projection"
            and payload["reason_code"] == "projection_persist_failed"
            and payload["checkpoint_rewritten"] is False
            and payload["raw_records_retained"] is True
            and payload["tokens_before"] > 0
            and payload["duration_ms"] >= 0
            for payload in fault_payloads
        ), fault_payloads
        repo.fail_methods.discard("save_candidate")
        watch.observe(fault_snapshot.values["messages"])

        # Recovery via manual compaction after failures.
        recovered_manual = await rig.compact_http("故障恢复后手动压缩", "manual-recovery")
        assert recovered_manual["compacted"] is True

        # 7. Human-gate interrupt / resume continues with projection and complete pairs.
        gate_tool_calls_before = filler.calls
        rig.script.enqueue(
            rig.script.tool_turn(
                "search_compounds",
                {"query": "需人工审批的配方复核"},
                "call-gate-e2e-1",
            ),
            AIMessage(content="人工确认后的工具结果已纳入分析。"),
        )
        calls_before_gate = len(rig.script.seen)
        gate_request = rig.run_request(
            900,
            "请执行需审批的配方复核。",
            review_mode=ReviewMode.MANUAL,
            tag="gate",
        )
        await rig.orchestrator.run(gate_request, "run-acc-gate-1")
        interrupted = await rig.orchestrator.checkpoint_for(sid)
        assert interrupted.interrupts and interrupted.values.get("pending_gate")
        assert filler.calls == gate_tool_calls_before
        assert len(rig.script.seen) - calls_before_gate == 1
        gate_checkpoint = [
            (m.id, str(m.content)) for m in interrupted.values["messages"]
        ]

        resume = RuntimeResumeRequest(
            session_id=sid,
            tenant_id=rig.tenant_id,
            user_id=rig.user_id,
            interrupt_id=interrupted.values["pending_gate"]["interrupt_id"],
            idempotency_key="idem-acc-gate-e2e",
            response=InterruptResponse(action=InterruptAction.CONFIRM),
            request_id="req-acc-gate-resume",
        )
        calls_before_resume = len(rig.script.seen)
        await rig.orchestrator.resume(resume, "run-acc-gate-resume")
        assert len(rig.script.seen) - calls_before_resume == 1
        resumed = await rig.orchestrator.checkpoint_for(sid)
        assert not resumed.interrupts and not resumed.values.get("pending_gate")
        assert filler.calls == gate_tool_calls_before + 1
        resumed_slice = resumed.values["messages"][: len(gate_checkpoint)]
        assert [(m.id, str(m.content)) for m in resumed_slice] == gate_checkpoint
        post_resume_prompt = rig.script.seen[-1]
        checks.assert_pairs_complete(post_resume_prompt)
        assert any(
            isinstance(m, ToolMessage) and m.tool_call_id == "call-gate-e2e-1"
            for m in post_resume_prompt
        )
        watch.observe(resumed.values["messages"])

        # 8. Pending async tool waits, manual compaction keeps pending pair out, wake resumes once.
        rig.script.enqueue(
            rig.script.tool_turn(
                "compute_properties",
                {"smiles": ["CCO"], "properties": ["density"]},
                "call-async-e2e-1",
            ),
            AIMessage(content="异步物性计算结果已汇总。"),
        )
        calls_before_async = len(rig.script.seen)
        await rig.run_turn("请发起异步物性计算并等待结果。", tag="async")
        waiting = await rig.orchestrator.checkpoint_for(sid)
        assert waiting.values.get("pending_waits")
        assert len(rig.script.seen) - calls_before_async == 1
        wait = waiting.values["pending_waits"][0]
        async_ai = next(
            m
            for m in waiting.values["messages"]
            if isinstance(m, AIMessage)
            and any(c["id"] == "call-async-e2e-1" for c in (m.tool_calls or []))
        )

        pending_compact = await rig.compact_http("异步等待期间的手动压缩", "manual-pending")
        assert pending_compact["projection_id"] is not None
        active_waiting = await rig.repo.get_active(thread_id)
        assert active_waiting is not None
        assert str(async_ai.id) not in active_waiting.covered_message_ids
        assert len(rig.script.seen) - calls_before_async == 1

        wake_request = rig.run_request(901, None, tag="wake")
        wake_request = wake_request.model_copy(
            update={
                "wakeups": [
                    OperationWakeup(
                        event_id="evt-acc-wake-e2e",
                        operation_id=wait["operation_id"],
                        tool_call_id=wait["tool_call_id"],
                        tool_name=wait["tool_name"],
                        correlation_id=wait.get("correlation_id") or wait["tool_call_id"],
                        status="completed",
                        output={"ok": True, "conductivity": "12.5 mS/cm", "density": "1.09 g/cm3"},
                    )
                ]
            }
        )
        calls_before_wake = len(rig.script.seen)
        await rig.orchestrator.wake(wake_request, "run-acc-wake-e2e")
        assert len(rig.script.seen) - calls_before_wake == 1
        woken = await rig.orchestrator.checkpoint_for(sid)
        assert not woken.values.get("pending_waits")
        final_wake_prompt = rig.script.seen[-1]
        checks.assert_pairs_complete(final_wake_prompt)
        assert any(
            isinstance(m, ToolMessage) and m.tool_call_id == "call-async-e2e-1"
            for m in final_wake_prompt
        )
        watch.observe(woken.values["messages"])
        watch.observe((await rig.orchestrator.checkpoint_for(sid)).values["messages"])

        # Note never rewritten by system/compaction, and no implicit memory index.
        async with archive_pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT version, content_sha256 FROM mcp_memory.hot_note_current "
                "WHERE tenant_id = %s AND session_id = %s",
                (rig.tenant_id, sid),
            )
            final_note = await cursor.fetchone()
            cursor = await conn.execute(
                "SELECT count(*) FROM mcp_memory.memory_index_revision WHERE session_id = %s",
                (sid,),
            )
            index_count_row = await cursor.fetchone()
            cursor = await conn.execute(
                "SELECT count(*) FROM session.raw_archive_search_entry "
                "WHERE session_id = ANY(%s) AND kind = 'model.request'",
                ([sid, sid_manual],),
            )
            search_model_req = int((await cursor.fetchone())[0])
            cursor = await conn.execute(
                "SELECT kind, count(*) FROM session.raw_archive_record "
                "WHERE session_id = ANY(%s) AND kind IN ('model.request', 'model.response') "
                "GROUP BY kind",
                ([sid, sid_manual],),
            )
            model_counts = {row[0]: int(row[1]) for row in await cursor.fetchall()}

        assert final_note is not None and int(final_note[0]) == 2
        assert str(final_note[1]) == note_sha_before
        assert index_count_row is not None and int(index_count_row[0]) == 0
        assert search_model_req == 0

        # 9. Zero extra LLM calls / provider tokens: scripted call count matches archived model I/O.
        all_records = await rig.archive_records()
        assert not [r for r in all_records if r.kind == "model.error"]
        model_requests_a = await rig.archive_records("model.request")
        call_responses_a = [
            r
            for r in await rig.archive_records("model.response")
            if "message_id" in r.payload
        ]
        assert len(model_requests_a) == len(call_responses_a)
        assert len(rig.script.seen) == model_counts["model.request"]
        assert all_records and all(r.actor.kind == "main_assistant" for r in all_records)

        schemas = rig.execution.context_assembly.schemas_for(
            (await rig.orchestrator.checkpoint_for(sid)).values
        )
        checks.assert_prompts_bounded_and_paired(rig.script.seen, schemas)
        assert checks.derived_messages(rig.script.seen[-1])

        # 10. Prometheus metrics endpoints over real HTTP expose compaction + retrieval telemetry.
        metrics_text = await rig.runtime_metrics_text()
        prom = PrometheusText()
        assert prom.total_matching(
            metrics_text,
            "sextans_compaction_total",
            {"trigger_source": "auto", "outcome": "success"},
        ) >= 1
        assert prom.total_matching(
            metrics_text,
            "sextans_compaction_total",
            {"trigger_source": "manual", "outcome": "success"},
        ) >= 2
        assert prom.total_matching(
            metrics_text, "sextans_compaction_total", {"outcome": "fallback_previous"}
        ) >= 1
        assert prom.total_matching(
            metrics_text,
            "sextans_compaction_failures_total",
            {"reason_code": "projection_persist_failed"},
        ) >= 1
        assert prom.total_matching(
            metrics_text, "sextans_compaction_duration_seconds_count", {}
        ) >= 5
        le_half = [
            value
            for labels, value in prom.samples(
                metrics_text, "sextans_compaction_duration_seconds_bucket"
            )
            if labels.get("le") == "0.5"
        ]
        assert le_half and sum(le_half) >= 1
        for metric in (
            "sextans_compaction_tokens_before_sum",
            "sextans_compaction_tokens_after_sum",
            "sextans_compaction_compression_ratio_sum",
        ):
            values = [value for _labels, value in prom.samples(metrics_text, metric)]
            assert values and sum(values) > 0, f"missing positive {metric}"
        prom.assert_low_cardinality(metrics_text, "sextans_compaction_")

        memory_metrics = await rig.memory_metrics_text()
        assert prom.total_matching(
            memory_metrics,
            "sextans_archive_retrieval_total",
            {"operation": "search", "mode": "bigram", "outcome": "success"},
        ) >= 1
        assert prom.total_matching(
            memory_metrics,
            "sextans_archive_retrieval_total",
            {"operation": "read", "mode": "btree", "outcome": "success"},
        ) >= 1
        assert prom.total_matching(
            memory_metrics,
            "sextans_archive_retrieval_total",
            {"operation": "window", "outcome": "success"},
        ) >= 1
        assert prom.total_matching(
            memory_metrics,
            "sextans_archive_retrieval_total",
            {"operation": "query", "mode": "sql", "outcome": "success"},
        ) >= 1
        for metric in (
            "sextans_archive_retrieval_duration_seconds_count",
            "sextans_archive_retrieval_rows_count",
            "sextans_archive_retrieval_bytes_sum",
        ):
            values = [value for _labels, value in prom.samples(memory_metrics, metric)]
            assert values and sum(values) > 0, f"missing retrieval metric {metric}"
        prom.assert_low_cardinality(memory_metrics, "sextans_archive_retrieval_")


class TestAdrMetricAcceptance:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_seeded_sessions_recall_p95_and_baseline_comparison(
        self, rig_factory: RigFactory
    ) -> None:
        RuntimeMetrics.reset()
        session_count = 12
        constraint_hits_total = 0
        constraint_probes_total = 0
        evidence_hits_total = 0
        evidence_probes_total = 0
        baseline_constraint_hits = 0
        baseline_evidence_hits = 0
        duration_samples_ms: list[float] = []
        budgets_checked = 0

        # Rotate probe presentation order deterministically per session seed.
        for seed in range(session_count):
            rig = await rig_factory.build(
                catalog_names=("search_compounds",),
                max_tokens=14000,
                max_result_chars=1500,
                active_skills=(),
                inject_probes=True,
                with_memory=False,
                with_db_session=False,
            )
            checks: PromptContractChecks = rig.checks
            await rig.run_turn("耐候涂层配方长期验证任务启动。", tag=f"s{seed}-open")

            # Distribute ten slot probes and the supersession pair across turns.
            slot_lines = {index: LEDGER_SLOTS[index][1] for index in range(len(LEDGER_SLOTS))}
            turn_texts = [
                "".join(slot_lines[i] for i in (1, 2, 3, 4)),
                "".join(slot_lines[i] for i in (5, 6, 8, 9)) + slot_lines[7],
                LEDGER_UPDATE_OLD,
                LEDGER_UPDATE_NEW,
                "继续核对常规工序与设备状态。",
            ]
            session_expected_slots = [marker for _label, _text, marker in LEDGER_SLOTS]
            for turn_index, user_text in enumerate(turn_texts):
                tool_count = 4
                rig.script.enqueue(
                    *[
                        rig.script.tool_turn(
                            "search_compounds",
                            {"query": f"配方耐候检索 {seed}-{turn_index}-{i}"},
                            f"call-s{seed}-t{turn_index}-{i}",
                        )
                        for i in range(tool_count)
                    ],
                    AIMessage(content=f"第{turn_index + 1}组检索分析完成。"),
                )
                await rig.run_turn(
                    user_text, tag=f"s{seed}-t{turn_index}"
                )

            # Final summary turn is the scored model context.
            before_final = len(rig.script.seen)
            await rig.run_turn("请汇总当前有效约束与关键实测证据。", tag=f"s{seed}-final")
            assert len(rig.script.seen) - before_final == 1

            prompt = rig.script.seen[-1]
            derived = checks.derived_text(prompt)
            assert derived, f"session {seed} expected an active derived projection"
            assert len(checks.derived_messages(prompt)) == 1
            ledger_section = derived.split("## 约束台账")[1].split("## 证据摘录")[0]
            assert "60 度" not in ledger_section

            constraint_hits = sum(1 for marker in session_expected_slots if marker in derived)
            evidence_markers = [marker for _text, marker in EVIDENCE_PROBES]
            evidence_hits = sum(1 for marker in evidence_markers if marker in derived)
            assert constraint_hits == len(session_expected_slots), (
                f"session {seed} lost constraints: {constraint_hits}/{len(session_expected_slots)}"
            )
            assert evidence_hits / len(evidence_markers) >= 0.99

            constraint_hits_total += constraint_hits
            constraint_probes_total += len(session_expected_slots)
            evidence_hits_total += evidence_hits
            evidence_probes_total += len(evidence_markers)

            # Deterministic ContextBudget.fit baseline on the same checkpoint messages.
            snapshot = await rig.orchestrator.checkpoint_for(rig.session_id)
            raw_messages = snapshot.values["messages"]
            schemas = rig.execution.context_assembly.schemas_for(snapshot.values)
            schema_tokens = checks.budget.estimate_text(
                json.dumps(schemas, ensure_ascii=False, default=str)
            )
            system_prompt = next(
                (str(m.content) for m in prompt if isinstance(m, SystemMessage)),
                "系统提示",
            )
            fitted = checks.budget.fit(
                system_prompt, raw_messages, extra_tokens=schema_tokens
            )
            fitted_text = "\n".join(str(m.content) for m in fitted.messages)
            baseline_constraint_hits += sum(
                1 for marker in session_expected_slots if marker in fitted_text
            )
            baseline_evidence_hits += sum(
                1 for marker in evidence_markers if marker in fitted_text
            )

            # Checkpoint still holds the original superseded constraint (never rewritten).
            human_texts = [
                str(m.content) for m in raw_messages if isinstance(m, HumanMessage)
            ]
            assert any(LEDGER_UPDATE_OLD in text for text in human_texts)
            assert not any("<derived_context" in text for text in human_texts)

            # Zero overflow and complete tool pairs on every model prompt.
            checks.assert_prompts_bounded_and_paired(rig.script.seen, schemas)
            budgets_checked += len(rig.script.seen)

            # Archive telemetry + local sync duration samples from real Postgres.
            compacted = await rig.archive_records("context.compacted")
            failed = await rig.archive_records("context.compaction.failed")
            assert not failed
            assert compacted
            for record in compacted:
                payload = record.payload
                assert payload["trigger_source"] == "auto"
                assert payload["from_fallback"] is False
                assert payload["sync_p95_target_ms"] == 500
                assert payload["tokens_after"] < payload["tokens_before"]
                assert 0 < payload["compression_ratio"] < 1
                duration_ms = float(payload["duration_ms"])
                assert duration_ms >= 0
                duration_samples_ms.append(duration_ms)

        constraint_recall = constraint_hits_total / constraint_probes_total
        evidence_recall = evidence_hits_total / evidence_probes_total
        baseline_constraint_recall = baseline_constraint_hits / constraint_probes_total
        baseline_evidence_recall = baseline_evidence_hits / evidence_probes_total

        assert constraint_recall >= 0.99
        assert constraint_hits_total == constraint_probes_total
        assert evidence_recall >= 0.99
        assert baseline_constraint_recall < constraint_recall
        assert baseline_evidence_recall < evidence_recall

        # ADR local synchronous p95 target is 500 ms (target never relaxed).
        assert len(duration_samples_ms) >= 40, len(duration_samples_ms)
        ordered = sorted(duration_samples_ms)
        p95_index = math.ceil(0.95 * len(ordered)) - 1
        local_p95_ms = ordered[p95_index]
        assert CompactionConfig().sync_p95_target_ms == 500
        assert local_p95_ms <= 500.0, f"local sync p95 {local_p95_ms} ms > 500 ms"
        assert budgets_checked >= session_count * 4

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.compaction.manual import ManualCompactionService
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.repository import InMemoryProjectionRepository
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.events import NullEventWriter
from runtime.app.execution.stack import ExecutionStack
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.main import RuntimeApplication
from runtime.app.operations import InMemoryOperationStore
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.registry import SkillRegistry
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


class HttpCompactionScriptedModel(BaseChatModel):
    turns: list[AIMessage] = Field(default_factory=list)
    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "manual-http-scripted-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _next_message(self) -> AIMessage:
        if self.turns:
            return self.turns.pop(0)
        return AIMessage(content="已完成当前轮分析", id=f"http-ai-{len(self.seen) + 1}")

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        message = self._next_message()
        self.seen.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._next_message()
        self.seen.append(list(messages))
        if message.tool_calls:
            for index, call in enumerate(message.tool_calls):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        tool_call_chunks=[
                            {
                                "name": call["name"],
                                "args": json.dumps(call["args"], ensure_ascii=False),
                                "id": call["id"],
                                "index": index,
                                "type": "tool_call_chunk",
                            }
                        ],
                    )
                )
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=str(message.content), id=message.id)
        )


class InMemorySessionLookup:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    async def exists(self, session_id: UUID, tenant_id: UUID) -> bool:
        return self.rows.get(str(session_id)) == str(tenant_id)


class ToggleableProjectionRepository:
    def __init__(self) -> None:
        self.inner = InMemoryProjectionRepository()
        self.fail_methods: set[str] = set()

    def _check(self, method: str) -> None:
        if method in self.fail_methods:
            raise ConnectionError(f"injected failure in {method}")

    async def save_candidate(self, projection, slots):
        self._check("save_candidate")
        return await self.inner.save_candidate(projection, slots)

    async def get_projection(self, projection_id):
        self._check("get_projection")
        return await self.inner.get_projection(projection_id)

    async def get_active(self, thread_id: str):
        self._check("get_active")
        return await self.inner.get_active(thread_id)

    async def activate(self, thread_id: str, projection_id) -> None:
        self._check("activate")
        await self.inner.activate(thread_id, projection_id)

    async def list_projections(self, thread_id: str):
        self._check("list_projections")
        return await self.inner.list_projections(thread_id)

    async def slots_for(self, projection_id):
        self._check("slots_for")
        return await self.inner.slots_for(projection_id)

    async def load_circuit(self, thread_id: str):
        self._check("load_circuit")
        return await self.inner.load_circuit(thread_id)

    async def save_circuit(self, circuit) -> None:
        self._check("save_circuit")
        await self.inner.save_circuit(circuit)


class ManualPendingTool:
    def __init__(self, operation_id: str, tool_call_id: str) -> None:
        self.operation_id = operation_id
        self.tool_call_id = tool_call_id

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "pending": True,
            "operation_id": self.operation_id,
            "correlation_id": self.tool_call_id,
        }


class ManualHttpHarness:
    def __init__(
        self,
        *,
        max_tokens: int = 4000,
        catalog: ToolCatalog | None = None,
        tools: dict[str, Any] | None = None,
        turns: list[AIMessage] | None = None,
        repo: Any | None = None,
    ) -> None:
        self.tenant_id = uuid4()
        self.user_id = uuid4()
        self.archive = InMemoryArchiveRecorder()
        self.repo = repo or InMemoryProjectionRepository()
        budget = ContextBudget(max_tokens=max_tokens, tool_output_max_chars=12000)
        self.model = HttpCompactionScriptedModel(turns=list(turns or []))
        events = NullEventWriter()
        skills = SkillRegistry.default()
        catalog = catalog if catalog is not None else ToolCatalog([])
        operations = InMemoryOperationStore()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        execution = ExecutionStack(
            llm=self.model,
            tools=tools or {},
            skills=skills,
            catalog=catalog,
            policy=policy,
            events=events,
            operations=operations,
            declarations=None,
            archive=self.archive,
            context_budget=budget,
            compaction_config=CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20
            ),
            projection_repository=self.repo,
        )
        self.compiled = ReActGraph(
            self.model,
            checkpointer=InMemorySaver(),
            execution=execution,
        ).compile()
        self.orchestrator = RunOrchestrator(
            self.compiled,
            events,
            idempotency=InMemoryIdempotencyStore(),
            skills=skills,
            operations=operations,
            archive=self.archive,
        )
        self.sessions = InMemorySessionLookup()
        assert execution.compactor is not None
        manual_service = ManualCompactionService(
            compactor=execution.compactor,
            checkpoints=self.orchestrator,
            prompts=execution.context_assembly,
            sessions=self.sessions,
        )
        self.settings = Settings.from_env()
        self.runtime = RuntimeApplication(settings=self.settings)
        self.runtime._orchestrator = self.orchestrator
        self.runtime._manual_compaction = manual_service

    def register_session(self, session_id: UUID) -> None:
        self.sessions.rows[str(session_id)] = str(self.tenant_id)

    def token(
        self,
        *,
        session_id: UUID | None,
        tenant_id: UUID | None = None,
        scope: str = "runtime:compact",
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        teammate_id: str | None = None,
    ) -> str:
        return InternalToken.issue(
            secret=self.settings.internal_jwt_secret,
            tenant_id=str(tenant_id or self.tenant_id),
            user_id=str(self.user_id),
            request_id=f"req-{uuid4().hex[:8]}",
            scope=scope,
            actor_kind=actor_kind,
            actor_id=actor_id,
            session_id=str(session_id) if session_id is not None else None,
            teammate_id=teammate_id,
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.runtime.app),
            base_url="http://runtime",
        )

    async def seed_main_history(
        self,
        session_id: UUID,
        *,
        turns: int = 7,
        filler_chars: int = 180,
        execution_id: str | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> None:
        for index in range(turns):
            request = RuntimeRunRequest(
                session_id=session_id,
                tenant_id=self.tenant_id,
                user_id=self.user_id,
                session_kind="research_task",
                message=RuntimeMessage(
                    id=uuid4(),
                    seq=index + 1,
                    content=[
                        {
                            "type": "text",
                            "text": (
                                f"约束{index}：溶剂只允许水系，温度不超过 50 度。"
                                + "细" * filler_chars
                            ),
                        }
                    ],
                ),
                request_id=f"req-seed-{session_id.hex[:6]}-{index}",
                role="member",
                execution_id=execution_id,
                actor_kind=actor_kind,
                actor_id=actor_id,
            )
            run_id = execution_id or str(session_id)
            await self.orchestrator.run(request, f"{run_id}-{index}")


class TestRuntimeManualCompactHttp:
    async def test_manual_http_compacts_below_threshold_without_llm_or_checkpoint_rewrite(
        self,
    ) -> None:
        harness = ManualHttpHarness(max_tokens=6000)
        session_id = uuid4()
        harness.register_session(session_id)
        await harness.seed_main_history(session_id, turns=8, filler_chars=220)
        checkpoint_before = await harness.orchestrator.checkpoint_for(session_id)
        pairs_before = [(m.id, m.content) for m in checkpoint_before.values["messages"]]
        model_calls_before = len(harness.model.seen)
        assert model_calls_before == 8

        body = {
            "session_id": str(session_id),
            "tenant_id": str(harness.tenant_id),
            "user_id": str(harness.user_id),
            "request_id": "req-manual-http-1",
            "focus": "保留压力约束",
        }
        async with harness.client() as client:
            response = await client.post(
                f"/internal/sessions/{session_id}/compact",
                json=body,
                headers={"Authorization": f"Bearer {harness.token(session_id=session_id)}"},
            )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["compacted"] is True
        assert payload["trigger_source"] == "manual"
        assert payload["focus"] == "保留压力约束"
        assert payload["projection_id"] is not None
        assert payload["content_hash"]
        assert payload["from_seq"] <= payload["to_seq"]
        assert payload["thread_id"] == str(session_id)
        assert payload["actor_kind"] == "main_assistant"
        assert payload["actor_id"] == "main"
        assert payload["fallback_view"] is None
        assert len(harness.model.seen) == model_calls_before

        checkpoint_after = await harness.orchestrator.checkpoint_for(session_id)
        assert [(m.id, m.content) for m in checkpoint_after.values["messages"]] == pairs_before
        active = await harness.repo.get_active(str(session_id))
        assert active is not None and str(active.projection_id) == payload["projection_id"]
        assert active.trigger_source == "manual"
        records = await harness.archive.list_records(session_id)
        compacted = [r for r in records if r.kind == "context.compacted"]
        assert compacted[-1].payload["trigger_source"] == "manual"
        assert compacted[-1].payload["focus"] == "保留压力约束"

    async def test_manual_http_auth_scope_tenant_and_missing_session_rejections(self) -> None:
        harness = ManualHttpHarness(max_tokens=6000)
        session_id = uuid4()
        harness.register_session(session_id)
        await harness.seed_main_history(session_id, turns=5)
        body = {
            "session_id": str(session_id),
            "tenant_id": str(harness.tenant_id),
            "user_id": str(harness.user_id),
            "request_id": "req-manual-auth",
        }
        url = f"/internal/sessions/{session_id}/compact"
        calls_before = len(harness.model.seen)
        async with harness.client() as client:
            no_token = await client.post(url, json=body)
            wrong_scope = await client.post(
                url,
                json=body,
                headers={
                    "Authorization": (
                        f"Bearer {harness.token(session_id=session_id, scope='runtime:run')}"
                    )
                },
            )
            wrong_tenant = await client.post(
                url,
                json=body,
                headers={
                    "Authorization": (
                        f"Bearer {harness.token(session_id=session_id, tenant_id=uuid4())}"
                    )
                },
            )
            other_session_claim = await client.post(
                url,
                json=body,
                headers={
                    "Authorization": f"Bearer {harness.token(session_id=uuid4())}"
                },
            )
            missing_id = uuid4()
            missing_body = {**body, "session_id": str(missing_id)}
            missing_session = await client.post(
                f"/internal/sessions/{missing_id}/compact",
                json=missing_body,
                headers={"Authorization": f"Bearer {harness.token(session_id=missing_id)}"},
            )
            unknown_target = await client.post(
                url,
                json={**body, "teammate_id": str(uuid4())},
                headers={"Authorization": f"Bearer {harness.token(session_id=session_id)}"},
            )

        assert no_token.status_code == 401
        assert wrong_scope.status_code == 401
        assert wrong_tenant.status_code == 403
        assert other_session_claim.status_code == 403
        assert missing_session.status_code == 404
        assert unknown_target.status_code == 404
        assert len(harness.model.seen) == calls_before
        assert await harness.repo.get_active(str(session_id)) is None

    async def test_manual_http_targets_teammate_thread_separately_from_main(self) -> None:
        harness = ManualHttpHarness(max_tokens=6000)
        session_id = uuid4()
        teammate_id = uuid4()
        harness.register_session(session_id)
        await harness.seed_main_history(session_id, turns=5)
        teammate_actor_id = str(uuid4())
        await harness.seed_main_history(
            session_id,
            turns=8,
            filler_chars=220,
            execution_id=f"teammate:{teammate_id}",
            actor_kind="teammate",
            actor_id=teammate_actor_id,
        )

        async with harness.client() as client:
            response = await client.post(
                f"/internal/sessions/{session_id}/compact",
                json={
                    "session_id": str(session_id),
                    "tenant_id": str(harness.tenant_id),
                    "user_id": str(harness.user_id),
                    "request_id": "req-manual-teammate",
                    "teammate_id": str(teammate_id),
                    "focus": "协作者节点整理",
                },
                headers={"Authorization": f"Bearer {harness.token(session_id=session_id)}"},
            )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["compacted"] is True
        assert payload["thread_id"] == f"teammate:{teammate_id}"
        assert payload["actor_kind"] == "teammate"
        assert payload["actor_id"] == teammate_actor_id
        teammate_active = await harness.repo.get_active(f"teammate:{teammate_id}")
        assert teammate_active is not None
        assert teammate_active.actor_id == teammate_actor_id
        assert teammate_active.trigger_source == "manual"
        assert await harness.repo.get_active(str(session_id)) is None

    @staticmethod
    def assert_prompt_pairs_complete(prompt: list[BaseMessage]) -> None:
        pending_ids: set[str] = set()
        for message in prompt:
            if isinstance(message, AIMessage):
                for call in message.tool_calls or []:
                    call_id = str(call.get("id"))
                    pending_ids.add(call_id)
            elif isinstance(message, ToolMessage):
                assert message.tool_call_id in pending_ids
                pending_ids.discard(message.tool_call_id)
        assert not pending_ids

    async def test_manual_http_rejects_cross_session_execution_id_target(self) -> None:
        harness = ManualHttpHarness(max_tokens=6000)
        session_a = uuid4()
        session_b = uuid4()
        harness.register_session(session_a)
        harness.register_session(session_b)
        await harness.seed_main_history(
            session_b, turns=8, filler_chars=220, execution_id=str(session_b)
        )

        async with harness.client() as client:
            response = await client.post(
                f"/internal/sessions/{session_a}/compact",
                json={
                    "session_id": str(session_a),
                    "tenant_id": str(harness.tenant_id),
                    "user_id": str(harness.user_id),
                    "request_id": "req-cross-session-target",
                    "execution_id": str(session_b),
                },
                headers={"Authorization": f"Bearer {harness.token(session_id=session_a)}"},
            )

        assert response.status_code in (403, 404)
        assert await harness.repo.get_active(str(session_a)) is None
        assert await harness.repo.get_active(str(session_b)) is None

    async def test_manual_http_pending_waits_protects_unfinished_block_and_wake(
        self,
    ) -> None:
        catalog = ToolCatalog(
            [
                ToolDefinition(
                    name="compute_properties",
                    description="compute",
                    args_schema={"type": "object", "properties": {}},
                    mcp_server="properties",
                )
            ]
        )
        tool_call_id = "call-manual-pending-1"
        operation_id = "op-manual-pending-1"
        harness = ManualHttpHarness(
            max_tokens=6000,
            catalog=catalog,
            tools={
                "compute_properties": ManualPendingTool(operation_id, tool_call_id)
            },
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "compute_properties",
                            "args": {"smiles": "CCO"},
                            "id": tool_call_id,
                        }
                    ],
                    id="ai-manual-pending",
                ),
                AIMessage(content="异步结果已收到并总结", id="ai-manual-after-wake"),
            ],
        )
        session_id = uuid4()
        thread_id = str(session_id)
        harness.register_session(session_id)
        config = {"configurable": {"thread_id": thread_id}}
        await harness.compiled.aupdate_state(
            config,
            {
                "messages": [
                    HumanMessage(
                        content="初始异步前置约束：水系体系。" + "前" * 3200,
                        id="mp-open",
                    ),
                    *[
                        HumanMessage(
                            content=f"前置记录{index}：" + "录" * 500,
                            id=f"mp-old-{index}",
                        )
                        for index in range(6)
                    ],
                    AIMessage(content="前置分析完成", id="mp-ai-0"),
                ],
                "session_id": thread_id,
            },
            as_node="__start__",
        )
        run_request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=harness.tenant_id,
            user_id=harness.user_id,
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "发起异步物性计算"}],
            ),
            request_id="req-manual-pending-run",
            active_skills=["molecule_screening"],
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
        )
        await harness.orchestrator.run(run_request, "run-manual-pending-1")
        waiting = await harness.orchestrator.checkpoint_for(session_id)
        assert [w["operation_id"] for w in waiting.values["pending_waits"]] == [operation_id]
        calls_before = len(harness.model.seen)
        checkpoint_messages_before = [
            (m.id, m.content) for m in waiting.values["messages"]
        ]
        active_before = await harness.repo.get_active(thread_id)

        async with harness.client() as client:
            response = await client.post(
                f"/internal/sessions/{session_id}/compact",
                json={
                    "session_id": thread_id,
                    "tenant_id": str(harness.tenant_id),
                    "user_id": str(harness.user_id),
                    "request_id": "req-manual-pending",
                    "focus": "pending 期间整理",
                },
                headers={"Authorization": f"Bearer {harness.token(session_id=session_id)}"},
            )

        assert response.status_code == 200, response.text
        assert len(harness.model.seen) == calls_before
        after_manual = await harness.orchestrator.checkpoint_for(session_id)
        assert [w["operation_id"] for w in after_manual.values["pending_waits"]] == [
            operation_id
        ]
        assert [
            (m.id, m.content) for m in after_manual.values["messages"]
        ] == checkpoint_messages_before
        active_after = await harness.repo.get_active(thread_id)
        if active_after is not None:
            assert "ai-manual-pending" not in active_after.covered_message_ids
            if active_before is not None:
                assert active_after.covered_count >= active_before.covered_count

        wake_request = run_request.model_copy(
            update={
                "message": None,
                "wakeups": [
                    OperationWakeup(
                        event_id="evt-manual-wake-1",
                        operation_id=operation_id,
                        tool_call_id=tool_call_id,
                        tool_name="compute_properties",
                        correlation_id=tool_call_id,
                        status="completed",
                        output={"ok": True, "conductivity": "12.5 mS/cm"},
                    )
                ],
            }
        )
        await harness.orchestrator.wake(wake_request, "run-manual-wake-1")

        woken = await harness.orchestrator.checkpoint_for(session_id)
        assert not woken.values["pending_waits"]
        assert len(harness.model.seen) == calls_before + 1
        self.assert_prompt_pairs_complete(harness.model.seen[-1])

    async def test_manual_http_interrupt_keeps_gate_and_resume_context_consistent(
        self,
    ) -> None:
        harness = ManualHttpHarness(
            max_tokens=8000,
            catalog=ToolCatalog.default(),
            tools={"search_compounds": lambda args: {"ok": True, "items": ["EC"]}},
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "成膜添加剂"},
                            "id": "call-manual-ir-1",
                        }
                    ],
                    id="ir-ai-manual-gated",
                ),
                AIMessage(content="恢复后的最终结论", id="ir-ai-manual-final"),
            ],
        )
        session_id = uuid4()
        thread_id = str(session_id)
        harness.register_session(session_id)
        config = {"configurable": {"thread_id": thread_id}}
        await harness.compiled.aupdate_state(
            config,
            {
                "messages": [
                    HumanMessage(
                        content="初始长任务：" + "约" * 3600, id="ir-manual-human-0"
                    ),
                    AIMessage(content="早期回复", id="ir-manual-ai-pre"),
                ],
                "session_id": thread_id,
            },
            as_node="__start__",
        )
        run_request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=harness.tenant_id,
            user_id=harness.user_id,
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "继续执行筛查工具"}],
            ),
            request_id="req-manual-ir-1",
            review_mode=ReviewMode.MANUAL,
            active_skills=["molecule_screening"],
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
        )
        await harness.orchestrator.run(run_request, "run-manual-ir-1")
        interrupted = await harness.orchestrator.checkpoint_for(session_id)
        assert interrupted.interrupts
        assert interrupted.values.get("pending_gate")
        checkpoint_before = [
            (m.id, m.content) for m in interrupted.values["messages"]
        ]
        calls_before = len(harness.model.seen)

        async with harness.client() as client:
            response = await client.post(
                f"/internal/sessions/{session_id}/compact",
                json={
                    "session_id": thread_id,
                    "tenant_id": str(harness.tenant_id),
                    "user_id": str(harness.user_id),
                    "request_id": "req-manual-during-interrupt",
                    "focus": "人工确认期间整理",
                },
                headers={"Authorization": f"Bearer {harness.token(session_id=session_id)}"},
            )

        assert response.status_code == 200, response.text
        assert response.json()["trigger_source"] == "manual"
        assert len(harness.model.seen) == calls_before
        still_interrupted = await harness.orchestrator.checkpoint_for(session_id)
        assert still_interrupted.interrupts
        assert (
            still_interrupted.values["pending_gate"]["interrupt_id"]
            == interrupted.values["pending_gate"]["interrupt_id"]
        )
        assert [
            (m.id, m.content) for m in still_interrupted.values["messages"]
        ] == checkpoint_before
        active = await harness.repo.get_active(thread_id)
        if active is not None:
            assert "ir-ai-manual-gated" not in active.covered_message_ids

        resume = RuntimeResumeRequest(
            session_id=session_id,
            tenant_id=harness.tenant_id,
            user_id=harness.user_id,
            interrupt_id=interrupted.values["pending_gate"]["interrupt_id"],
            idempotency_key="idem-manual-ir-1",
            response=InterruptResponse(action=InterruptAction.CONFIRM),
            request_id="req-manual-ir-resume",
        )
        await harness.orchestrator.execute_resume(resume, "run-manual-ir-resume")

        after = await harness.orchestrator.checkpoint_for(session_id)
        assert not after.interrupts
        after_pairs = [(m.id, m.content) for m in after.values["messages"]]
        for pair in checkpoint_before:
            assert pair in after_pairs
        self.assert_prompt_pairs_complete(harness.model.seen[-1])

    async def test_manual_http_open_circuit_attempt_and_success_resets_circuit(self) -> None:
        fault_repo = ToggleableProjectionRepository()
        fault_repo.fail_methods.add("save_candidate")
        harness = ManualHttpHarness(
            max_tokens=2500, repo=fault_repo
        )
        session_id = uuid4()
        thread_id = str(session_id)
        harness.register_session(session_id)
        config = {"configurable": {"thread_id": thread_id}}
        seeded = [
            HumanMessage(
                content=f"约束第{index}条：浓度记录" + f"水{index}" * 160,
                id=f"cir-msg-{index}",
            )
            for index in range(12)
        ]
        seeded.append(HumanMessage(content="最新指令：保持恒温。", id="cir-last"))
        await harness.compiled.aupdate_state(
            config,
            {
                "messages": seeded,
                "session_id": thread_id,
                "tenant_id": str(harness.tenant_id),
                "user_id": str(harness.user_id),
                "run_id": "run-manual-circuit",
                "request_id": "req-manual-circuit",
                "actor_kind": "main_assistant",
                "actor_id": "main",
            },
            as_node="__start__",
        )
        for _ in range(3):
            await harness.compiled.ainvoke({}, config=config)
        opened = await fault_repo.load_circuit(thread_id)
        assert opened is not None and opened.circuit_open is True

        async with harness.client() as client:
            failed_response = await client.post(
                f"/internal/sessions/{session_id}/compact",
                json={
                    "session_id": thread_id,
                    "tenant_id": str(harness.tenant_id),
                    "user_id": str(harness.user_id),
                    "request_id": "req-manual-circuit-fail",
                    "focus": "故障期手动尝试",
                },
                headers={"Authorization": f"Bearer {harness.token(session_id=session_id)}"},
            )
            assert failed_response.status_code == 200, failed_response.text
            failed_body = failed_response.json()
            assert failed_body["compacted"] is False
            assert failed_body["fallback_view"] == "deterministic_trim"
            still_open = await fault_repo.load_circuit(thread_id)
            assert still_open is not None and still_open.circuit_open is True
            assert still_open.consecutive_failures == 4

            fault_repo.fail_methods.discard("save_candidate")
            ok_response = await client.post(
                f"/internal/sessions/{session_id}/compact",
                json={
                    "session_id": thread_id,
                    "tenant_id": str(harness.tenant_id),
                    "user_id": str(harness.user_id),
                    "request_id": "req-manual-circuit-ok",
                    "focus": "恢复后手动整理",
                },
                headers={"Authorization": f"Bearer {harness.token(session_id=session_id)}"},
            )

        assert ok_response.status_code == 200, ok_response.text
        ok_body = ok_response.json()
        assert ok_body["compacted"] is True
        assert ok_body["trigger_source"] == "manual"
        closed = await fault_repo.load_circuit(thread_id)
        assert closed is not None and closed.circuit_open is False
        assert closed.consecutive_failures == 0
        active = await harness.repo.get_active(thread_id)
        assert active is not None and active.trigger_source == "manual"
        records = await harness.archive.list_records(session_id)
        failures = [r for r in records if r.kind == "context.compaction.failed"]
        assert failures[-1].payload["trigger_source"] == "manual"
        assert failures[-1].payload["focus"] == "故障期手动尝试"

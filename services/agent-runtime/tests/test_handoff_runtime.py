from __future__ import annotations

import json
import os
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field, PrivateAttr
from runtime.app.graph import ReActGraph
from runtime.app.handoff.consumer import (
    HandoffConsumer,
    HandoffInitializationError,
    RuntimeHandoffInitializer,
)
from runtime.app.handoff.draft import (
    HandoffDraftError,
    HandoffDraftGraph,
    HandoffDraftRunner,
    HandoffDraftUnavailable,
)
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.operations import InMemoryOperationStore
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.registry import SkillRegistry
from sextans.common import InternalToken
from sextans.contracts import (
    HandoffConfirmedEvent,
    HandoffDraftRequest,
    OperationWakeup,
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
)


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


DRAFT_JSON = json.dumps(
    {
        "prompt": "基于上游候选分子筛选满足高镍三元电解液要求的配方。",
        "payload": {
            "candidates": [
                {
                    "molecule_id": "M-001",
                    "smiles": "O=S1(=O)CCCO1",
                    "name": "1,3-丙烷磺酸内酯",
                    "properties": {"homo_ev": -7.1},
                    "rank": 1,
                    "rationale": "成膜性能好",
                }
            ],
            "criteria": {"weights": {"homo_ev": -1.0}},
            "evidence_refs": ["P-1"],
        },
        "artifact_refs": ["art-1", "art-missing"],
        "suggested_skills": ["formulation_screening", "not_a_skill"],
        "redaction_notes": ["凭据"],
    },
    ensure_ascii=False,
)


class DraftAwareModel(BaseChatModel):
    """Returns a handoff draft JSON for drafting prompts and a normal reply otherwise."""

    seen: list[list[BaseMessage]] = Field(default_factory=list)
    _scripted: ScriptedChatModel = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        self._scripted = ScriptedChatModel(responder=self._reply)

    def _reply(self, messages: list[BaseMessage]) -> str:
        self.seen.append(list(messages))
        if any(
            isinstance(message, SystemMessage) and "交接文档草稿" in str(message.content)
            for message in messages
        ):
            return DRAFT_JSON
        return "已收到你的消息"

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._scripted._generate(messages)

    async def _astream(self, messages, *args, **kwargs):
        async for chunk in self._scripted._astream(messages, *args, **kwargs):
            yield chunk


class FlakyHandoffInitializer:
    def __init__(self) -> None:
        self.attempts = 0
        self.run_ids: list[str] = []

    async def initialize(self, event: HandoffConfirmedEvent, run_id: str) -> bool:
        self.attempts += 1
        self.run_ids.append(run_id)
        if self.attempts == 1:
            raise HandoffInitializationError("boom")
        return True


class RecordingHandoffInitializer:
    def __init__(self) -> None:
        self.seen: list[str] = []
        self.run_ids: list[str] = []

    async def initialize(self, event: HandoffConfirmedEvent, run_id: str) -> bool:
        self.seen.append(event.handoff_id)
        self.run_ids.append(run_id)
        return True




















class PendingComputeTool:
    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "pending": True,
            "operation_id": "operation-1",
            "correlation_id": "call-async",
        }


class FakeAsyncRedis:
    def __init__(self) -> None:
        self.entries: list[tuple[str, dict]] = []
        self.pending: list[tuple[str, dict]] = []
        self.acked: list[tuple[str, ...]] = []
        self.groups: list[str] = []
        self.claimed: list[tuple[str, str, str, int]] = []

    async def xgroup_create(self, key, group, id="0", mkstream=False):
        self.groups.append(group)
        return True

    async def xreadgroup(self, group, consumer, streams, count=None, block=None):
        entries, self.entries = self.entries, []
        if not entries:
            return []
        return [(next(iter(streams)), entries)]

    async def xautoclaim(
        self, key, group, consumer, min_idle_time=0, start_id="0-0", count=50
    ):
        self.claimed.append((key, group, consumer, min_idle_time))
        entries, self.pending = self.pending, []
        return [start_id, entries, []]

    async def xack(self, key, group, *ids):
        self.acked.append(ids)
        return len(ids)

    async def aclose(self):
        return None


class TestHandoffRuntime:
    def make_request(self, text: str = "找适合高镍三元电解液的成膜添加剂") -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": text}]),
            request_id="req-1",
            active_skills=["molecule_screening"],
        )

    def make_event(self, session_id=None, tenant_id=None, user_id=None) -> HandoffConfirmedEvent:
        return HandoffConfirmedEvent(
            handoff_id=str(uuid4()),
            from_session_id=str(uuid4()),
            to_session_id=str(session_id or uuid4()),
            tenant_id=str(tenant_id or uuid4()),
            user_id=str(user_id or uuid4()),
            stage="formulation",
            instruction="优先考虑成膜性能",
            prompt="基于上游候选分子筛选满足高镍三元电解液要求的配方。",
            payload={
                "candidates": [{"molecule_id": "M-001", "name": "1,3-丙烷磺酸内酯"}],
                "criteria": {"weights": {"homo_ev": -1.0}},
                "evidence_refs": ["P-1"],
            },
            artifact_refs=["art-upstream-1"],
            suggested_skills=["formulation_screening"],
            review_mode="auto",
            request_id="req-handoff",
        )

    async def test_handoff_draft_node_produces_draft_without_polluting_messages(self) -> None:
        checkpointer = InMemorySaver()
        model = DraftAwareModel()
        graph = ReActGraph(model, checkpointer=checkpointer).compile()
        orchestrator = RunOrchestrator(graph, FakeEventWriter())
        request = self.make_request()
        await orchestrator.run(request, "run-1")
        config = {"configurable": {"thread_id": str(request.session_id)}}
        await graph.aupdate_state(config, {"artifacts": ["art-1"]})
        before = await graph.aget_state(config)
        before_messages = [m.content for m in before.values["messages"]]

        runner = HandoffDraftRunner(
            graph, HandoffDraftGraph(model).compile(), SkillRegistry.default()
        )
        draft = await runner.draft(request.session_id, "优先考虑成膜性能")

        assert draft.from_stage == "molecule"
        assert draft.to_stage == "formulation"
        assert draft.instruction == "优先考虑成膜性能"
        assert draft.prompt == "基于上游候选分子筛选满足高镍三元电解液要求的配方。"
        assert draft.payload["candidates"][0]["molecule_id"] == "M-001"
        assert draft.artifact_refs == ["art-1"]
        assert draft.suggested_skills == ["formulation_screening"]
        assert draft.redaction_notes == ["凭据"]

        after = await graph.aget_state(config)
        assert [m.content for m in after.values["messages"]] == before_messages
        assert len(after.values["messages"]) == 2

    async def test_handoff_draft_requires_existing_thread_state(self) -> None:
        graph = ReActGraph(DraftAwareModel(), checkpointer=InMemorySaver()).compile()
        runner = HandoffDraftRunner(
            graph, HandoffDraftGraph(DraftAwareModel()).compile(), SkillRegistry.default()
        )
        with pytest.raises(HandoffDraftUnavailable):
            await runner.draft(uuid4(), "")

    async def test_handoff_draft_rejects_invalid_llm_output(self) -> None:
        graph = ReActGraph(
            ScriptedChatModel(responder=lambda _m: "not json"), checkpointer=InMemorySaver()
        ).compile()
        session_id = uuid4()
        config = {"configurable": {"thread_id": str(session_id)}}
        await graph.aupdate_state(
            config, {"messages": [AIMessage(content="hi")], "stage": "molecule"}
        )
        runner = HandoffDraftRunner(
            graph,
            HandoffDraftGraph(ScriptedChatModel(responder=lambda _m: "not json")).compile(),
            SkillRegistry.default(),
        )
        with pytest.raises(HandoffDraftError):
            await runner.draft(session_id, "")

    async def test_handoff_draft_endpoint_returns_draft_and_checks_tenant(self) -> None:
        checkpointer = InMemorySaver()
        model = DraftAwareModel()
        graph = ReActGraph(model, checkpointer=checkpointer).compile()
        orchestrator = RunOrchestrator(graph, FakeEventWriter())
        request = self.make_request()
        await orchestrator.run(request, "run-1")
        application = RuntimeApplication()
        application._handoff_runner = HandoffDraftRunner(
            graph, HandoffDraftGraph(model).compile(), SkillRegistry.default()
        )
        payload = HandoffDraftRequest(
            session_id=str(request.session_id),
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            instruction="说明",
            request_id="req-draft",
        )
        def authorization(tenant_id: str) -> str:
            token = InternalToken.issue(
                secret=os.environ["INTERNAL_JWT_SECRET"],
                tenant_id=tenant_id,
                user_id=str(request.user_id),
                request_id="req-draft",
                scope="runtime:handoff_draft",
            )
            return f"Bearer {token}"

        draft = await application.draft_handoff(
            str(request.session_id), payload, authorization(str(request.tenant_id))
        )
        assert draft.to_stage == "formulation"

        with pytest.raises(HTTPException) as mismatch:
            await application.draft_handoff(
                str(request.session_id), payload, authorization(str(uuid4()))
            )
        assert mismatch.value.status_code == 403

    async def test_handoff_event_initializes_thread_with_handoff_state_and_runs_first_turn(
        self,
    ) -> None:
        checkpointer = InMemorySaver()
        model = DraftAwareModel()
        graph = ReActGraph(model, checkpointer=checkpointer).compile()
        events = FakeEventWriter()
        orchestrator = RunOrchestrator(graph, events)
        initializer = RuntimeHandoffInitializer(graph, orchestrator)
        consumer = HandoffConsumer(initializer, events)
        event = self.make_event()

        initialized = await consumer.handle_event("evt-1", event.model_dump_json())
        assert initialized is True

        config = {"configurable": {"thread_id": event.to_session_id}}
        snapshot = await graph.aget_state(config)
        values = snapshot.values
        assert values["handoff_context"]["handoff_id"] == event.handoff_id
        assert values["handoff_init_status"] == "completed"
        assert values["handoff_context"]["artifact_refs"] == ["art-upstream-1"]
        assert values["active_skills"] == ["formulation_screening"]
        assert values["stage"] == "formulation"
        assert [m.type for m in values["messages"]] == ["human", "ai"]
        assert values["messages"][0].content == event.prompt

        system_prompt = next(
            str(m.content)
            for m in model.seen[-1]
            if isinstance(m, SystemMessage)
        )
        assert "M-001" in system_prompt
        assert "art-upstream-1" in system_prompt
        assert "不能读取上级会话的聊天记录" in system_prompt

        types = [kind for _sid, kind, _data in events.events]
        assert SSEEventType.MESSAGE_COMPLETED in types
        assert SSEEventType.RUN_COMPLETED in types
        assert all(sid == event.to_session_id for sid, _kind, _data in events.events)

        # Redelivery of the same event is idempotent and does not run another turn.
        assert await consumer.handle_event("evt-1", event.model_dump_json()) is False
        completed = [
            kind for _sid, kind, _data in events.events if kind == SSEEventType.RUN_COMPLETED
        ]
        assert len(completed) == 1

    async def test_handoff_suggested_skills_persist_into_followup_messages(self) -> None:
        checkpointer = InMemorySaver()
        model = DraftAwareModel()
        graph = ReActGraph(model, checkpointer=checkpointer).compile()
        events = FakeEventWriter()
        orchestrator = RunOrchestrator(graph, events)
        consumer = HandoffConsumer(RuntimeHandoffInitializer(graph, orchestrator), events)
        event = self.make_event()

        assert await consumer.handle_event("evt-skills", event.model_dump_json()) is True
        assert event.suggested_skills == ["formulation_screening"]

        followup = RuntimeRunRequest(
            session_id=UUID(event.to_session_id),
            tenant_id=UUID(event.tenant_id),
            user_id=UUID(event.user_id),
            stage="formulation",
            message=RuntimeMessage(
                id=uuid4(), seq=2, content=[{"type": "text", "text": "继续筛选配方"}]
            ),
            request_id="req-handoff-followup",
            active_skills=[],
        )
        await orchestrator.run(followup, "run-followup")

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": event.to_session_id}}
        )
        assert snapshot.values["active_skills"] == ["formulation_screening"]
        assert snapshot.values["active_skills"] != list(
            SkillRegistry.default().default_for_stage("formulation")
        )

    async def test_initialization_failure_emits_initializing_failed_and_retry_succeeds(
        self,
    ) -> None:
        events = FakeEventWriter()

        consumer = HandoffConsumer(FlakyHandoffInitializer(), events)
        event = self.make_event()

        assert await consumer.handle_event("evt-fail", event.model_dump_json()) is False
        status_events = [
            data
            for _sid, kind, data in events.events
            if kind == SSEEventType.SESSION_STATUS
        ]
        assert [data["status"] for data in status_events] == ["initializing_failed"]
        assert status_events[0]["run_id"] == consumer._initializer.run_ids[0]

        assert await consumer.handle_event("evt-retry", event.model_dump_json()) is True
        assert consumer._initializer.attempts == 2
        assert consumer._initializer.run_ids[1] != consumer._initializer.run_ids[0]

    async def test_handoff_failure_emits_failed_run_id_and_retry_runs_first_turn_again(
        self,
    ) -> None:
        calls = {"count": 0}

        def respond(_messages: list[BaseMessage]) -> str:
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("provider down")
            return "已根据交接文档完成首轮。"

        graph = ReActGraph(
            ScriptedChatModel(responder=respond), checkpointer=InMemorySaver()
        ).compile()
        events = FakeEventWriter()
        orchestrator = RunOrchestrator(graph, events)
        consumer = HandoffConsumer(RuntimeHandoffInitializer(graph, orchestrator), events)
        event = self.make_event()

        assert await consumer.handle_event("evt-first", event.model_dump_json()) is False
        status_events = [
            data
            for _sid, kind, data in events.events
            if kind == SSEEventType.SESSION_STATUS
        ]
        assert [data["status"] for data in status_events] == [
            "running",
            "idle",
            "initializing_failed",
        ]
        errors = [data for _sid, kind, data in events.events if kind == SSEEventType.ERROR]
        failed_run_id = status_events[0]["run_id"]
        assert errors[-1]["run_id"] == failed_run_id
        assert status_events[1]["run_id"] == failed_run_id
        assert status_events[2]["run_id"] == failed_run_id

        assert await consumer.handle_event("evt-retry", event.model_dump_json()) is True
        assert calls["count"] == 2
        config = {"configurable": {"thread_id": event.to_session_id}}
        snapshot = await graph.aget_state(config)
        assert snapshot.values["handoff_context"]["handoff_id"] == event.handoff_id
        assert [m.type for m in snapshot.values["messages"]] == ["human", "ai"]
        assert snapshot.values["messages"][-1].content == "已根据交接文档完成首轮。"

        retry_statuses = [
            data
            for _sid, kind, data in events.events
            if kind == SSEEventType.SESSION_STATUS
        ][3:]
        assert [data["status"] for data in retry_statuses] == ["running", "idle"]
        assert retry_statuses[0]["run_id"] != failed_run_id

        assert await consumer.handle_event("evt-duplicate", event.model_dump_json()) is False
        assert calls["count"] == 2
        completed = [
            data
            for _sid, kind, data in events.events
            if kind == SSEEventType.RUN_COMPLETED
        ]
        assert [data["status"] for data in completed] == ["error", "completed"]

    async def test_retry_reruns_first_turn_when_failed_thread_already_has_ai_message(
        self,
    ) -> None:
        calls = {"count": 0}

        def respond(_messages: list[BaseMessage]) -> str:
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("provider down")
            return "重试后的首轮回复"

        graph = ReActGraph(
            ScriptedChatModel(responder=respond), checkpointer=InMemorySaver()
        ).compile()
        events = FakeEventWriter()
        consumer = HandoffConsumer(
            RuntimeHandoffInitializer(graph, RunOrchestrator(graph, events)), events
        )
        event = self.make_event()
        config = {"configurable": {"thread_id": event.to_session_id}}

        assert await consumer.handle_event("evt-fail", event.model_dump_json()) is False
        await graph.aupdate_state(config, {"messages": [AIMessage(content="中途部分回复")]})

        assert await consumer.handle_event("evt-retry", event.model_dump_json()) is True
        assert calls["count"] == 2
        snapshot = await graph.aget_state(config)
        assert snapshot.values["handoff_context"]["handoff_id"] == event.handoff_id
        assert snapshot.values["messages"][-1].content == "重试后的首轮回复"

    async def test_handoff_waiting_first_turn_completes_after_wake_and_blocks_duplicates(
        self,
    ) -> None:
        operations = InMemoryOperationStore()
        events = FakeEventWriter()
        graph = ReActGraph(
            ScriptedToolModel(
                turns=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {"name": "compute_properties", "args": {}, "id": "call-async"}
                        ],
                    ),
                    AIMessage(content="异步结果已返回"),
                ]
            ),
            tools={"compute_properties": PendingComputeTool()},
            checkpointer=InMemorySaver(),
            events=events,
            operations=operations,
            catalog=ToolCatalog(
                [ToolDefinition("compute_properties", "properties", {"type": "object"})]
            ),
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, operations=operations, skills=SkillRegistry.default()
        )
        consumer = HandoffConsumer(RuntimeHandoffInitializer(graph, orchestrator), events)
        event = self.make_event().model_copy(
            update={"stage": "molecule", "suggested_skills": ["molecule_screening"]}
        )
        config = {"configurable": {"thread_id": event.to_session_id}}

        assert await consumer.handle_event("evt-wait", event.model_dump_json()) is True
        waiting = await graph.aget_state(config)
        assert waiting.values["pending_waits"][0]["operation_id"] == "operation-1"
        assert waiting.values["handoff_init_status"] == "pending"
        assert await consumer.handle_event("evt-wait-dup", event.model_dump_json()) is False
        assert (await graph.aget_state(config)).values["handoff_init_status"] == "pending"

        wake = RuntimeRunRequest(
            session_id=UUID(event.to_session_id),
            tenant_id=UUID(event.tenant_id),
            user_id=UUID(event.user_id),
            stage="molecule",
            session_kind="legacy_stage",
            request_id="req-wake-handoff",
            wakeups=[
                OperationWakeup(
                    event_id="completion:operation-1",
                    operation_id="operation-1",
                    tool_call_id="call-async",
                    tool_name="compute_properties",
                    correlation_id="call-async",
                    status="completed",
                    output={"ok": True, "answer": 42},
                    run_id="run-handoff",
                )
            ],
        )
        await orchestrator.wake(wake, "wake-handoff")

        finished = await graph.aget_state(config)
        assert finished.values["handoff_init_status"] == "completed"
        assert finished.values["messages"][-1].content == "异步结果已返回"
        assert finished.values["handoff_context"]["handoff_id"] == event.handoff_id
        event_count = len(events.events)
        completed_count = len(
            [e for e in events.events if e[1] == SSEEventType.RUN_COMPLETED]
        )
        message_count = len(
            [e for e in events.events if e[1] == SSEEventType.MESSAGE_COMPLETED]
        )

        assert await consumer.handle_event("evt-after-wake", event.model_dump_json()) is False
        assert (await graph.aget_state(config)).values["handoff_init_status"] == "completed"
        # The declined duplicate emits only a terminal idle status; no new turn runs.
        after = events.events[event_count:]
        assert [kind for _sid, kind, _data in after] == [SSEEventType.SESSION_STATUS]
        assert after[0][2]["status"] == "idle"
        assert after[0][2]["run_id"]
        assert len([e for e in events.events if e[1] == SSEEventType.RUN_COMPLETED]) == (
            completed_count
        )
        assert len([e for e in events.events if e[1] == SSEEventType.MESSAGE_COMPLETED]) == (
            message_count
        )

    async def test_successful_handoff_is_not_reinitialized_by_a_new_event_id(self) -> None:
        calls = {"count": 0}

        def respond(_messages: list[BaseMessage]) -> str:
            calls["count"] += 1
            return "首轮回复"

        graph = ReActGraph(
            ScriptedChatModel(responder=respond), checkpointer=InMemorySaver()
        ).compile()
        events = FakeEventWriter()
        consumer = HandoffConsumer(
            RuntimeHandoffInitializer(graph, RunOrchestrator(graph, events)), events
        )
        event = self.make_event()

        assert await consumer.handle_event("evt-1", event.model_dump_json()) is True
        assert await consumer.handle_event("evt-2", event.model_dump_json()) is False
        assert calls["count"] == 1
        completed = [
            data
            for _sid, kind, data in events.events
            if kind == SSEEventType.RUN_COMPLETED
        ]
        assert len(completed) == 1

    async def test_declined_retry_of_completed_handoff_emits_terminal_idle_status(
        self,
    ) -> None:
        calls = {"count": 0}

        def respond(_messages: list[BaseMessage]) -> str:
            calls["count"] += 1
            return "首轮回复"

        graph = ReActGraph(
            ScriptedChatModel(responder=respond), checkpointer=InMemorySaver()
        ).compile()
        events = FakeEventWriter()
        consumer = HandoffConsumer(
            RuntimeHandoffInitializer(graph, RunOrchestrator(graph, events)), events
        )
        event = self.make_event()

        assert await consumer.handle_event("evt-1", event.model_dump_json()) is True
        assert await consumer.handle_event("evt-retry", event.model_dump_json()) is False
        assert calls["count"] == 1
        statuses = [
            data
            for _sid, kind, data in events.events
            if kind == SSEEventType.SESSION_STATUS
        ]
        assert [data["status"] for data in statuses] == ["running", "idle", "idle"]
        assert statuses[-1]["run_id"] != statuses[0]["run_id"]
        assert len([e for e in events.events if e[1] == SSEEventType.RUN_COMPLETED]) == 1
        assert len([e for e in events.events if e[1] == SSEEventType.MESSAGE_COMPLETED]) == 1

    async def test_existing_handoff_thread_with_final_ai_reply_is_not_reinitialized(
        self,
    ) -> None:
        calls = {"count": 0}

        def respond(_messages: list[BaseMessage]) -> str:
            calls["count"] += 1
            return "不应被调用"

        graph = ReActGraph(
            ScriptedChatModel(responder=respond), checkpointer=InMemorySaver()
        ).compile()
        events = FakeEventWriter()
        consumer = HandoffConsumer(
            RuntimeHandoffInitializer(graph, RunOrchestrator(graph, events)), events
        )
        event = self.make_event()
        config = {"configurable": {"thread_id": event.to_session_id}}
        await graph.aupdate_state(
            config,
            {
                "handoff_context": {"handoff_id": event.handoff_id},
                "messages": [
                    HumanMessage(content=event.prompt),
                    AIMessage(content="已完成的回复"),
                ],
            },
        )

        assert await consumer.handle_event("evt-legacy", event.model_dump_json()) is False
        assert calls["count"] == 0
        statuses = [
            data
            for _sid, kind, data in events.events
            if kind == SSEEventType.SESSION_STATUS
        ]
        assert [data["status"] for data in statuses] == ["idle"]

    async def test_handoff_consumer_polls_acks_and_dedupes_by_event_id(self) -> None:
        events = FakeEventWriter()

        redis = FakeAsyncRedis()
        event = self.make_event()
        redis.entries.append(("1-0", {"event_id": "evt-1", "event": event.model_dump_json()}))
        redis.entries.append(("2-0", {"event_id": "evt-1", "event": event.model_dump_json()}))
        initializer = RecordingHandoffInitializer()
        consumer = HandoffConsumer(initializer, events, client=redis, group="test-group")

        assert await consumer.poll_once(block_ms=0) == 2
        assert redis.acked == [("1-0", "2-0")]
        assert initializer.seen == [event.handoff_id]

    async def test_handoff_consumer_reclaims_idle_pending_entries(self) -> None:
        events = FakeEventWriter()

        redis = FakeAsyncRedis()
        event = self.make_event()
        redis.pending.append(("1-0", {"event_id": "evt-pending", "event": event.model_dump_json()}))
        initializer = RecordingHandoffInitializer()
        consumer = HandoffConsumer(
            initializer,
            events,
            client=redis,
            group="test-group",
            claim_idle_ms=1234,
        )

        assert await consumer.poll_once(block_ms=0) == 1
        assert redis.claimed == [("handoff:events", "test-group", consumer._consumer, 1234)]
        assert redis.acked == [("1-0",)]
        assert initializer.seen == [event.handoff_id]

        # Redelivery of the reclaimed entry is deduplicated by event id.
        redis.pending.append(("1-0", {"event_id": "evt-pending", "event": event.model_dump_json()}))
        assert await consumer.poll_once(block_ms=0) == 1
        assert initializer.seen == [event.handoff_id]

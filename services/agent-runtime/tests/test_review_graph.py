from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.archive.repository import ArchiveRecorder
from runtime.app.gate.idempotency import (
    InMemoryIdempotencyStore,
    ResumeInProgress,
    ResumeReceipt,
)
from runtime.app.gate.model import InterruptNotPending
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.review.classifier import ScriptedReviewClassifier
from runtime.app.review.model import ClassifierVerdict
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.runs import RunRegistry
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    ResumeConfirmationData,
    ReviewDecision,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)


class RecordingTeammateCreator:
    """Create-teammate tool double that records the context of each call."""

    def __init__(self, contexts: list[Any]) -> None:
        self._contexts = contexts

    async def invoke(self, _args, context):
        self._contexts.append(context)
        return {"ok": True}


class UnavailableArchive(ArchiveRecorder):
    """Archive recorder double that rejects confirmed-interrupt appends."""

    def __init__(self) -> None:
        self._inner = InMemoryArchiveRecorder()
        self.offline = True

    async def append(self, draft):
        if draft.kind == "interrupt.confirmed" and self.offline:
            raise ArchiveUnavailable("archive unavailable")
        return await self._inner.append(draft)

    async def list_records(self, session_id):
        return await self._inner.list_records(session_id)


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind == event_type]


class TestReviewGraph:
    def make_request(
        self,
        *,
        review_mode: ReviewMode = ReviewMode.AUTO,
        active_skills: list[str] | None = None,
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "找成膜添加剂"}]
            ),
            request_id="req-1",
            review_mode=review_mode,
            active_skills=active_skills if active_skills is not None else ["molecule_screening"],
        )

    def make_resume(
        self,
        request: RuntimeRunRequest,
        interrupt_id: str,
        *,
        action: InterruptAction = InterruptAction.CONFIRM,
        args: dict[str, Any] | None = None,
        key: str = "idem-1",
    ) -> RuntimeResumeRequest:
        return RuntimeResumeRequest(
            session_id=request.session_id,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            interrupt_id=interrupt_id,
            idempotency_key=key,
            response=InterruptResponse(action=action, args=args),
            request_id="req-resume",
        )

    def tool_call_model(
        self, name: str = "search_compounds", args: dict | None = None
    ) -> ScriptedToolModel:
        call = {"name": name, "args": args or {"query": "成膜添加剂", "top_k": 5}, "id": "call-1"}
        return ScriptedToolModel(
            turns=[
                AIMessage(content="", tool_calls=[call]),
                AIMessage(content="已完成查询并整理结果"),
            ]
        )

    def build(
        self,
        model: ScriptedToolModel,
        tools: dict[str, Any],
        *,
        classifier: Any = None,
        checkpointer: Any = None,
    ) -> tuple[Any, FakeEventWriter, RunOrchestrator]:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        rules = DeterministicReviewRules.default(skills, catalog)
        policy = ReviewPolicy(rules, classifier)
        events = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools=tools,
            checkpointer=checkpointer or InMemorySaver(),
            policy=policy,
            skills=skills,
            catalog=catalog,
            events=events,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills
        )
        return graph, events, orchestrator

    async def test_allow_path_executes_tool_and_emits_review_and_tool_events(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True, "items": [{"id": "c1"}]}

        classifier = ScriptedReviewClassifier()
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-1")

        assert calls == [{"query": "成膜添加剂", "top_k": 5}]
        review = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert len(review) == 1
        assert review[0]["decision"] == "allow"
        assert review[0]["tool_name"] == "search_compounds"
        assert review[0]["mcp_server"] == "compound"
        started = events.of_type(SSEEventType.TOOL_CALL_STARTED)
        assert started[0]["tool_call_id"] == "call-1"
        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)
        assert completed[0]["status"] == "success"
        assert completed[0]["output"] == {"ok": True, "items": [{"id": "c1"}]}
        assert completed[0]["review_result"] == "allow"
        completed = events.of_type(SSEEventType.MESSAGE_COMPLETED)[0]
        assert completed["content"][0]["text"] == "已完成查询并整理结果"
        assert events.of_type(SSEEventType.RUN_COMPLETED)
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert [m.type for m in snapshot.values["messages"]] == ["human", "ai", "tool", "ai"]

    async def test_deny_path_returns_structured_reason_and_agent_continues(self) -> None:
        calls: list[dict] = []

        def validate(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        model = self.tool_call_model("validate_formulation", {"components": [{"name": "EC"}]})
        graph, events, orchestrator = self.build(model, {"validate_formulation": validate})
        request = self.make_request(active_skills=["molecule_screening"])
        await orchestrator.run(request, "run-2")

        assert calls == []
        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "capability_whitelist"
        assert events.of_type(SSEEventType.TOOL_CALL_STARTED) == []
        completed = events.of_type(SSEEventType.MESSAGE_COMPLETED)
        assert completed[0]["content"][0]["text"] == "已完成查询并整理结果"
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = snapshot.values["messages"][2]
        payload = json.loads(tool_message.content)
        assert payload["ok"] is False
        assert payload["decision"] == "deny"
        assert payload["review_result"] == "deny"
        assert payload["reason"] == "该查询不在当前已启用能力允许的范围内"
        assert payload["error"]["code"] == "REVIEW_DENIED"
        assert payload["error"]["details"]["rule"] == "capability_whitelist"

    async def test_escalate_interrupts_then_confirm_resumes_and_executes(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True, "items": []}

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "批量检索需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-3")

        assert calls == []
        assert events.of_type(SSEEventType.REVIEW_DECIDED)[0]["decision"] == "escalate"
        interrupt = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]
        assert interrupt["run_id"] == "run-3"
        assert interrupt["reviews"][0]["tool_name"] == "search_compounds"
        assert interrupt["reviews"][0]["input"] == {"query": "成膜添加剂", "top_k": 5}
        assert events.of_type(SSEEventType.SESSION_STATUS)[-1]["status"] == "interrupted"
        assert events.of_type(SSEEventType.MESSAGE_COMPLETED) == []
        terminal = events.of_type(SSEEventType.RUN_COMPLETED)
        assert len(terminal) == 1
        assert terminal[0]["run_id"] == "run-3"
        assert terminal[0]["status"] == "waiting"

        resume = self.make_resume(request, interrupt["interrupt_id"])
        run_id = await orchestrator.resume(resume, "run-4")
        assert run_id == "run-4"
        assert calls == [{"query": "成膜添加剂", "top_k": 5}]
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[0]
        assert resolved["interrupt_id"] == interrupt["interrupt_id"]
        assert resolved["action"] == "confirm"
        assert resolved["decisions"][0]["decision"] == "allow"
        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        assert completed["review_result"] == "escalate"
        completed = events.of_type(SSEEventType.MESSAGE_COMPLETED)[0]
        assert completed["content"][0]["text"] == "已完成查询并整理结果"
        assert events.of_type(SSEEventType.RUN_COMPLETED)
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert [m.type for m in snapshot.values["messages"]] == ["human", "ai", "tool", "ai"]

    async def test_interrupt_status_is_emitted_before_interrupt_requested(self) -> None:
        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "批量检索需您确认")}
        )
        _graph, events, orchestrator = self.build(
            self.tool_call_model(),
            {"search_compounds": lambda _args: {"ok": True, "items": []}},
            classifier=classifier,
        )
        request = self.make_request()
        await orchestrator.run(request, "run-3")

        kinds = [kind for _sid, kind, _data in events.events]
        interrupt_index = kinds.index(SSEEventType.INTERRUPT_REQUESTED)
        assert interrupt_index >= 1
        assert kinds[interrupt_index - 1] == SSEEventType.SESSION_STATUS
        assert events.events[interrupt_index - 1][2]["status"] == "interrupted"
        assert events.events[interrupt_index - 1][2]["run_id"] == "run-3"

    async def test_resume_is_idempotent_by_key_and_does_not_reexecute(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-5")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]

        first = await orchestrator.resume(
            self.make_resume(request, interrupt_id, key="idem-a"), "run-6"
        )
        event_count = len(events.events)
        second = await orchestrator.resume(
            self.make_resume(request, interrupt_id, key="idem-a"), "run-7"
        )

        assert first == "run-6"
        assert second == "run-6"
        assert calls == [{"query": "成膜添加剂", "top_k": 5}]
        assert len(events.events) == event_count

    async def test_edit_args_resumes_with_new_arguments_and_revalidates(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-8")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]

        await orchestrator.resume(
            self.make_resume(
                request,
                interrupt_id,
                action=InterruptAction.EDIT,
                args={"query": "成膜添加剂", "top_k": 3},
            ),
            "run-9",
        )
        assert calls == [{"query": "成膜添加剂", "top_k": 3}]
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[0]
        assert resolved["action"] == "edit"
        assert resolved["decisions"][0]["decision"] == "allow"
        assert resolved["decisions"][0]["input"] == {"query": "成膜添加剂", "top_k": 3}

    async def test_edit_args_that_violate_rules_are_denied(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-10")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]

        await orchestrator.resume(
            self.make_resume(
                request,
                interrupt_id,
                action=InterruptAction.EDIT,
                args={"query": "成膜添加剂", "top_k": 0},
            ),
            "run-11",
        )
        assert calls == []
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[0]
        assert resolved["decisions"][0]["decision"] == "deny"
        assert resolved["decisions"][0]["rule"] == "argument_schema"
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        payload = json.loads(snapshot.values["messages"][2].content)
        assert payload["decision"] == "deny"
        assert payload["review_result"] == "escalate"

    async def test_reject_resumes_with_structured_denial_and_agent_continues(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-12")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]

        await orchestrator.resume(
            self.make_resume(request, interrupt_id, action=InterruptAction.REJECT, key="idem-r"),
            "run-13",
        )
        assert calls == []
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[0]
        assert resolved["action"] == "reject"
        assert resolved["decisions"][0]["decision"] == "deny"
        assert resolved["decisions"][0]["rule"] == "human_reject"
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        payload = json.loads(snapshot.values["messages"][2].content)
        assert payload["decision"] == "deny"
        assert payload["review_result"] == "escalate"
        assert payload["reason"] == "用户拒绝了该查询"
        completed = events.of_type(SSEEventType.MESSAGE_COMPLETED)[0]
        assert completed["content"][0]["text"] == "已完成查询并整理结果"

    async def test_manual_mode_escalates_every_tool_call(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        classifier = ScriptedReviewClassifier()
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request(review_mode=ReviewMode.MANUAL)
        await orchestrator.run(request, "run-14")

        assert calls == []
        assert events.of_type(SSEEventType.REVIEW_DECIDED)[0]["decision"] == "escalate"
        assert events.of_type(SSEEventType.REVIEW_DECIDED)[0]["rule"] == "manual_mode"
        assert events.of_type(SSEEventType.INTERRUPT_REQUESTED)

    async def test_resume_without_pending_interrupt_raises_conflict(self) -> None:
        def search(args: dict) -> dict:
            return {"ok": True}

        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}
        )
        request = self.make_request()
        await orchestrator.run(request, "run-15")
        with pytest.raises(InterruptNotPending):
            await orchestrator.resume(self.make_resume(request, "gate-missing"), "run-16")

    async def test_resume_with_wrong_interrupt_id_raises_conflict(self) -> None:
        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(),
            {"search_compounds": lambda args: {"ok": True}},
            classifier=classifier,
        )
        request = self.make_request()
        await orchestrator.run(request, "run-17")
        with pytest.raises(InterruptNotPending):
            await orchestrator.resume(self.make_resume(request, "gate-wrong"), "run-18")

    async def test_tool_failure_is_reported_and_agent_continues(self) -> None:
        def broken(args: dict) -> dict:
            raise RuntimeError("service down")

        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": broken}
        )
        request = self.make_request()
        await orchestrator.run(request, "run-19")

        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        assert completed["status"] == "error"
        assert completed["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        completed = events.of_type(SSEEventType.MESSAGE_COMPLETED)[0]
        assert completed["content"][0]["text"] == "已完成查询并整理结果"

    async def test_concurrent_resume_with_different_keys_executes_once(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(), {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-20")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]

        first, second = await asyncio.gather(
            orchestrator.resume(self.make_resume(request, interrupt_id, key="idem-a"), "run-21"),
            orchestrator.resume(self.make_resume(request, interrupt_id, key="idem-b"), "run-22"),
        )

        assert first == second
        assert first in {"run-21", "run-22"}
        assert calls == [{"query": "成膜添加剂", "top_k": 5}]
        assert len(events.of_type(SSEEventType.INTERRUPT_RESOLVED)) == 1
        assert len(events.of_type(SSEEventType.MESSAGE_COMPLETED)) == 1

    async def test_expired_prelaunch_reservation_is_recovered_only_for_its_decision(self) -> None:
        calls: list[dict] = []
        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(),
            {"search_compounds": lambda args: calls.append(args) or {"ok": True}},
            classifier=classifier,
        )
        request = self.make_request()
        await orchestrator.run(request, "before-restart")
        gate = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]
        resume = self.make_resume(request, gate)
        store = InMemoryIdempotencyStore()
        await store.put_if_absent(
            str(request.session_id),
            resume.idempotency_key,
            ResumeReceipt(
                "reserved", gate, fingerprint=resume.response.fingerprint(),
                attempt_id="abandoned", reserved_at=1.0,
            ),
        )
        restarted = RunOrchestrator(graph, events, idempotency=store)
        with pytest.raises(InterruptNotPending):
            await restarted.resume(
                self.make_resume(request, gate, action=InterruptAction.REJECT), "reserved"
            )
        assert not calls
        assert await restarted.resume(resume, "reserved") == "reserved"
        with pytest.raises(ResumeInProgress):
            await store.launch(str(request.session_id), resume.idempotency_key, "main", "abandoned")
        assert await restarted.resume(resume, "reserved") == "reserved"
        assert len(calls) == 1

    async def test_interrupt_identity_binds_actor_run_and_review_batch(self) -> None:
        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        graph, events, orchestrator = self.build(
            self.tool_call_model(),
            {"search_compounds": lambda args: {"ok": True}},
            classifier=classifier,
        )
        worker_a = uuid4()
        worker_b = uuid4()
        request = self.make_request().model_copy(
            update={
                "session_kind": "research_task",
                "actor_kind": "teammate",
                "actor_id": f"teammate:{worker_a}",
                "execution_id": f"teammate:{worker_a}",
            }
        )
        await orchestrator.run(request, "run-worker-a")
        first = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]

        resumed = self.make_resume(request, first["interrupt_id"]).model_copy(
            update={
                "run_id": "run-worker-a",
                "execution_id": f"teammate:{worker_a}",
                "actor_kind": "teammate",
                "actor_id": f"teammate:{worker_a}",
            }
        )
        await orchestrator.resume(resumed, "run-worker-a-resume")
        request_with_same_call = self.make_request().model_copy(
            update={
                "session_id": request.session_id,
                "session_kind": "research_task",
                "actor_kind": "teammate",
                "actor_id": f"teammate:{worker_b}",
                "execution_id": f"teammate:{worker_b}",
            }
        )
        await orchestrator.run(request_with_same_call, "run-worker-b")
        second = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[-1]

        assert first["actor_kind"] == "teammate"
        assert first["actor_id"] == f"teammate:{worker_a}"
        assert second["actor_id"] == f"teammate:{worker_b}"
        assert first["interrupt_id"] != second["interrupt_id"]
        snapshot = await graph.aget_state({"configurable": {"thread_id": f"teammate:{worker_a}"}})
        assert not snapshot.interrupts

    async def test_batch_edit_requires_an_explicit_mapping_for_every_escalated_call(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True}

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "甲", "top_k": 5},
                            "id": "call-a",
                        },
                        {
                            "name": "search_compounds",
                            "args": {"query": "乙", "top_k": 5},
                            "id": "call-b",
                        },
                    ],
                ),
                AIMessage(content="逐项结果已保留"),
            ]
        )
        graph, events, orchestrator = self.build(
            model, {"search_compounds": search}, classifier=classifier
        )
        request = self.make_request()
        await orchestrator.run(request, "run-batch")
        interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]
        resume = self.make_resume(request, interrupt_id, action=InterruptAction.EDIT)
        resume.response.edits = {"call-a": {"query": "仅修改甲", "top_k": 2}}

        await orchestrator.resume(resume, "run-batch-edited")

        assert calls == [{"query": "仅修改甲", "top_k": 2}]
        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[0]["decisions"]
        by_call = {item["tool_call_id"]: item for item in resolved}
        assert by_call["call-a"]["decision"] == "allow"
        assert by_call["call-b"]["decision"] == "deny"
        assert by_call["call-b"]["input"] == {"query": "乙", "top_k": 5}

    async def test_teammate_gate_is_visible_before_waiting_completion(self) -> None:
        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
        )
        _graph, events, orchestrator = self.build(
            self.tool_call_model(),
            {"search_compounds": lambda _args: {"ok": True}},
            classifier=classifier,
        )
        request = self.make_request().model_copy(
            update={
                "execution_id": f"teammate:{uuid4()}",
                "actor_kind": "teammate",
                "actor_id": f"teammate:{uuid4()}",
                "allowed_tools": ["search_compounds"],
            }
        )
        await orchestrator.run(request, "teammate-run")
        kinds = [kind for _sid, kind, _data in events.events]
        assert kinds.index(SSEEventType.INTERRUPT_REQUESTED) < kinds.index(
            SSEEventType.RUN_COMPLETED
        )

    async def test_cancelled_actor_cannot_start_or_resume(self) -> None:

        registry = RunRegistry(retain_cancellations=True)
        _graph, _events, orchestrator = self.build(
            self.tool_call_model(),
            {"search_compounds": lambda _args: {"ok": True}},
        )
        request = self.make_request()
        await registry.cancel(str(request.session_id))
        assert (
            await registry.start(
                str(request.session_id),
                "cancelled-run",
                lambda: orchestrator.run(request, "cancelled-run"),
            )
            is None
        )
        with pytest.raises(InterruptNotPending):
            await orchestrator.begin_resume(
                self.make_resume(request, "cancelled-gate"),
                "cancelled-resume",
                actor_is_cancelled=registry.is_cancelled(str(request.session_id)),
            )

    async def test_failed_cancellation_does_not_tombstone_a_teammate(self) -> None:

        registry = RunRegistry(retain_cancellations=True)
        session_id = str(uuid4())
        release = asyncio.Event()

        async def active_run() -> None:
            await release.wait()

        task = await registry.start(session_id, "run-current", active_run)
        assert task is not None
        assert await registry.cancel(session_id, "run-stale") is False
        assert registry.is_cancelled(session_id) is False
        assert await registry.cancel(session_id, "run-current") is True
        assert registry.is_cancelled(session_id) is True
        release.set()
        await registry.aclose()

    async def test_activated_skill_extends_main_delegation_scope_without_expanding_teammate(
        self,
    ) -> None:
        contexts = []

        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "activate_skill",
                            "args": {"skill_id": "molecule_screening"},
                            "id": "activate",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "create_teammate",
                            "args": {"name": "调查员", "task": "独立调查"},
                            "id": "delegate",
                        }
                    ],
                ),
                AIMessage(content="已委派"),
            ]
        )
        _graph, events, orchestrator = self.build(
            model, {"create_teammate": RecordingTeammateCreator(contexts)}
        )
        await orchestrator.run(self.make_request(active_skills=[]), "main-activation")

        assert "search_compounds" in contexts[0].allowed_tools

        teammate_model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "activate_skill",
                            "args": {"skill_id": "molecule_screening"},
                            "id": "activate-teammate",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "create_teammate",
                            "args": {"name": "调查员", "task": "独立调查"},
                            "id": "delegate-teammate",
                        }
                    ],
                ),
                AIMessage(content="已处理"),
            ]
        )
        _graph, _events, orchestrator = self.build(
            teammate_model, {"create_teammate": RecordingTeammateCreator(contexts)}
        )
        teammate = self.make_request(active_skills=[]).model_copy(
            update={
                "actor_kind": "teammate",
                "actor_id": f"teammate:{uuid4()}",
                "execution_id": f"teammate:{uuid4()}",
                "allowed_tools": ["create_teammate"],
            }
        )
        await orchestrator.run(teammate, "teammate-activation")
        assert contexts[-1].allowed_tools == ("create_teammate",)

    async def test_confirmation_gate_and_decisions_are_permanent_raw_archive_facts(self) -> None:

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需人工确认")}
        )
        archive = InMemoryArchiveRecorder()
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        events = FakeEventWriter()
        graph = ReActGraph(
            self.tool_call_model(),
            tools={"search_compounds": lambda args: {"ok": True, "items": []}},
            checkpointer=InMemorySaver(),
            policy=ReviewPolicy(DeterministicReviewRules.default(skills, catalog), classifier),
            skills=skills,
            catalog=catalog,
            events=events,
            archive=archive,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills, archive=archive
        )
        request = self.make_request()
        await orchestrator.run(request, "run-archive-gate")
        requested = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]
        resume = self.make_resume(
            request, requested["interrupt_id"], key="archive-confirmation-key"
        )

        resume = resume.model_copy(update={"run_id": "run-archive-resume"})
        resume.confirmation = ResumeConfirmationData(
            confirmation_id=request.user_id,
            confirmation_version=1,
            resolved_version=2,
            decided_by=request.user_id,
            original_run_id="run-archive-gate",
            tool_call_ids=["call-1"],
        )
        await orchestrator.resume(resume, "run-archive-resume")

        records = await archive.list_records(request.session_id)
        by_kind = {
            kind: [item for item in records if item.kind == kind]
            for kind in (
                "review.decided",
                "interrupt.requested",
                "interrupt.confirmed",
                "interrupt.resolved",
            )
        }
        assert by_kind["review.decided"][0].payload["decision"] == "escalate"
        assert by_kind["interrupt.requested"][0].payload == requested
        assert by_kind["interrupt.confirmed"][0].payload == {
            "interrupt_id": requested["interrupt_id"],
            "idempotency_key": "archive-confirmation-key",
            "response": {"action": "confirm", "args": None, "edits": None},
            "confirmation_id": str(request.user_id),
            "confirmation_version": 1,
            "resolved_version": 2,
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "execution_id": None,
            "run_id": "run-archive-gate",
            "resume_run_id": "run-archive-resume",
            "decided_by": str(request.user_id),
            "tool_call_ids": ["call-1"],
        }
        assert by_kind["interrupt.resolved"][0].payload["action"] == "confirm"
        assert all(item.integrity == "complete" for records in by_kind.values() for item in records)
        await orchestrator.resume(resume, "run-archive-replay")
        replayed = await archive.list_records(request.session_id)
        assert sum(item.kind == "interrupt.confirmed" for item in replayed) == 1

        # Old deployments persisted only the gate and run. Recover the decision
        # from the verified archive, never from the retrying caller.
        legacy = InMemoryIdempotencyStore()
        await legacy.put_if_absent(
            str(request.session_id),
            resume.idempotency_key,
            ResumeReceipt("run-archive-resume", requested["interrupt_id"]),
        )
        restarted = RunOrchestrator(graph, events, idempotency=legacy, archive=archive)
        assert await restarted.resume(resume, "run-archive-resume") == "run-archive-resume"
        with pytest.raises(InterruptNotPending):
            changed = resume.model_copy(
                update={"response": InterruptResponse(action=InterruptAction.REJECT)}
            )
            await restarted.resume(changed, "run-archive-resume")
        missing = RunOrchestrator(graph, events, idempotency=legacy)
        with pytest.raises(InterruptNotPending):
            await missing.resume(resume, "run-archive-resume")
        assert await archive.list_records(request.session_id) == replayed

    async def test_confirmation_archive_failure_prevents_resume_tool_effects(self) -> None:

        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需人工确认")}
        )
        archive = UnavailableArchive()
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        events = FakeEventWriter()
        graph = ReActGraph(
            self.tool_call_model(),
            tools={"search_compounds": lambda args: {"ok": True, "items": []}},
            checkpointer=InMemorySaver(),
            policy=ReviewPolicy(DeterministicReviewRules.default(skills, catalog), classifier),
            skills=skills,
            catalog=catalog,
            events=events,
            archive=archive,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills, archive=archive
        )
        request = self.make_request()
        await orchestrator.run(request, "run-archive-gate")
        requested = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]
        resume = self.make_resume(request, requested["interrupt_id"], key="failed-archive-key")

        resume.confirmation = ResumeConfirmationData(
            confirmation_id=request.user_id,
            confirmation_version=1,
            resolved_version=2,
            decided_by=request.user_id,
            original_run_id="run-archive-gate",
            tool_call_ids=["call-1"],
        )
        with pytest.raises(ArchiveUnavailable):
            await orchestrator.resume(resume, "run-archive-resume")
        records = await archive.list_records(request.session_id)
        assert not any(item.kind == "tool.call" for item in records)
        assert not events.of_type(SSEEventType.INTERRUPT_RESOLVED)

        # An Outbox retry uses the same preallocated run even after a failed append.
        archive.offline = False
        for _ in range(2):
            assert await orchestrator.resume(resume, "run-archive-resume") == "run-archive-resume"
        records = await archive.list_records(request.session_id)
        assert sum(item.kind == "interrupt.confirmed" for item in records) == 1
        assert len(events.of_type(SSEEventType.INTERRUPT_RESOLVED)) == 1

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from presentation_test_support import StaticSourceToolResultReader
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.authoritative_records import ArchiveListSourceToolResultReader
from runtime.app.context import ContextBudget
from runtime.app.events import RedisEventWriter
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.presentation import (
    GenerateInterfaceTool,
    PresentationClassifier,
    PresentationContext,
    PresentationGate,
    PresentationOutcome,
    SourceToolResult,
)
from runtime.app.presentation.classifier import LlmPresentationClassifier
from runtime.app.presentation.model import PRESENTATION_FILTER_MARKER, TermMatcher
from runtime.app.presentation_rules import PresentationRulesConfigLoader
from runtime.app.presentation_runtime import PresentationGateFactory
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_PROGRAM_DOWNGRADE_CHARS,
    INTERFACE_PROGRAM_MAX_CHARS,
    INTERFACE_SCHEMA_VERSION,
    INTERFACE_TOOL_NAME,
    ActorKind,
    InterfaceDescriptor,
    InterruptAction,
    InterruptResponse,
    PresentationDecision,
    PresentationRecord,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)

VALID_PROGRAM = (
    "root = Col([title, table])\n"
    'title = Title("候选分子")\n'
    'table = Table(["名称", "SMILES"], [["候选 A", "CCO"], ["候选 B", "CCN"]])'
)


class InterfaceDescriptorFactory:
    def __call__(self, program: str = VALID_PROGRAM, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program,
            "source_tool_call_ids": ["call-1"],
        }
        payload.update(overrides)
        return payload


interface_descriptor = InterfaceDescriptorFactory()


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind == event_type]

    def types(self) -> list[SSEEventType]:
        return [kind for _sid, kind, _data in self.events]


class RecordingClassifier:
    def __init__(self, outcome: PresentationOutcome | Exception) -> None:
        self.outcome = outcome
        self.calls: list[tuple[InterfaceDescriptor, PresentationContext]] = []

    async def classify(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome:
        self.calls.append((descriptor, context))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class PresentationGraphHarness:
    def context(self, session_id: str = "session-1") -> PresentationContext:
        return PresentationContext(tenant_id="tenant-1", user_id="user-1", session_id=session_id)

    def make_request(
        self,
        *,
        active_skills: list[str] | None = None,
        allowed_tools: list[str] | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        review_mode: ReviewMode = ReviewMode.AUTO,
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage=None,
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "把查询结果展示成表格"}]
            ),
            request_id="req-interface",
            active_skills=active_skills if active_skills is not None else [],
            allowed_tools=allowed_tools,
            actor_kind=actor_kind,
            actor_id=actor_id,
            review_mode=review_mode,
        )

    def model_for(
        self, args: dict[str, Any], *, text: str = "已生成界面说明。", call_id: str = "call-iface"
    ) -> ScriptedToolModel:
        return ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": INTERFACE_TOOL_NAME, "args": args, "id": call_id}],
                ),
                AIMessage(content=text),
            ]
        )

    def build(
        self,
        model: ScriptedToolModel,
        *,
        classifier: RecordingClassifier | None = None,
        gate: PresentationGate | None = None,
        context_budget: ContextBudget | None = None,
        source_reader: Any = None,
        extra_tools: dict[str, Any] | None = None,
        archive: InMemoryArchiveRecorder | None = None,
    ) -> tuple[Any, FakeEventWriter, RunOrchestrator, InMemoryArchiveRecorder]:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        rules = DeterministicReviewRules.default(skills, catalog)
        policy = ReviewPolicy(rules)
        events = FakeEventWriter()
        archive = archive if archive is not None else InMemoryArchiveRecorder()
        resolved_gate = gate or PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=source_reader or StaticSourceToolResultReader(),
        )
        graph = ReActGraph(
            model,
            tools={
                INTERFACE_TOOL_NAME: GenerateInterfaceTool(),
                **(extra_tools or {}),
            },
            checkpointer=InMemorySaver(),
            policy=policy,
            skills=skills,
            catalog=catalog,
            events=events,
            archive=archive,
            context_budget=context_budget,
            presentation=resolved_gate,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills, archive=archive
        )
        return graph, events, orchestrator, archive


class TestGenerateInterfaceAllowPath:
    async def test_allowed_interface_emits_event_after_tool_completion_and_archives_descriptor(
        self,
    ) -> None:
        harness = PresentationGraphHarness()
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        graph, events, orchestrator, archive = harness.build(model)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        types = events.types()
        assert types.index(SSEEventType.TOOL_CALL_COMPLETED) < types.index(
            SSEEventType.INTERFACE_GENERATED
        )
        reviews = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert len(reviews) == 1
        assert reviews[0]["decision"] == "allow"
        assert reviews[0]["tool_name"] == INTERFACE_TOOL_NAME
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)[0]
        assert generated["tenant_id"] == str(request.tenant_id)
        assert generated["interface_id"] == "call-iface"
        assert generated["tool_call_id"] == "call-iface"
        assert generated["descriptor"] == {**descriptor, "surface": "message"}
        assert generated["decision"] == "allow"
        assert generated["reason"]
        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        assert completed["status"] == "success"
        assert completed["output"]["descriptor"] == {**descriptor, "surface": "message"}
        assert completed["output"]["presentation"]["decision"] == "allow"
        assert completed["output"]["presentation"]["reason"]

        records = await archive.list_records(request.session_id)
        results = [
            record
            for record in records
            if record.kind == "tool.result"
            and isinstance(record.payload, dict)
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        assert len(results) == 1
        archived_output = results[0].payload["output"]
        assert archived_output["descriptor"] == {**descriptor, "surface": "message"}
        assert archived_output["presentation"]["decision"] == "allow"

    async def test_full_descriptor_is_archived_when_context_truncates_tool_output(self) -> None:
        harness = PresentationGraphHarness()
        program = 'root = Col([Text("' + "甲" * 400 + '")])'
        descriptor = interface_descriptor(program)
        seen_tool_contents: list[str] = []

        def build_turn(messages, index, _thread_id):
            if index == 0:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": INTERFACE_TOOL_NAME,
                            "args": {"descriptor": descriptor},
                            "id": "call-iface",
                        }
                    ],
                )
            tool_message = next(
                message for message in messages if getattr(message, "type", None) == "tool"
            )
            seen_tool_contents.append(str(tool_message.content))
            return AIMessage(content="已读取")

        model = ScriptedToolModel(turn_builder=build_turn)
        budget = ContextBudget(max_tokens=32000, tool_output_max_chars=200)
        graph, _events, orchestrator, archive = harness.build(model, context_budget=budget)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        assert len(seen_tool_contents) == 1
        visible = json.loads(seen_tool_contents[0])
        assert visible["truncated"] is True
        assert program not in seen_tool_contents[0]
        records = await archive.list_records(request.session_id)
        archived = next(
            record
            for record in records
            if record.kind == "tool.result"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        )
        assert archived.payload["output"]["descriptor"]["program"] == program


class TestDeterministicPresentationRules:
    @pytest.mark.parametrize(
        ("program", "rule", "code"),
        [
            (
                'root = Col([Text("本 Agent 的说明")])',
                "interface_terminology",
                "INTERFACE_BANNED_TERM",
            ),
            ('root = Col([UnknownWidget("x")])', "interface_whitelist", "UNKNOWN_COMPONENT"),
            (
                'root = Col([Button("继续提问", Action([@ToAssistant("A"), @ToAssistant("B")]))])',
                "interface_whitelist",
                "UNKNOWN_COMPONENT",
            ),
            (
                'got = Query("search", {})\nroot = Col([Text("x")])',
                "interface_read_only",
                "INTERFACE_STATEMENT_FORBIDDEN",
            ),
            (
                'got = Mutation("save", {})\nroot = Col([Text("x")])',
                "interface_read_only",
                "INTERFACE_STATEMENT_FORBIDDEN",
            ),
            (
                "root = Col([Text(@Random(1, 2))])",
                "interface_determinism",
                "NON_DETERMINISTIC_FUNCTION",
            ),
            (
                'root = Col([Button("运行", @Run("save"))])',
                "interface_actions",
                "ACTION_NOT_ALLOWED",
            ),
            ('hello = Col([Text("x")])', "interface_structure", "MISSING_ROOT"),
            (
                'root = Col([Text("' + "甲" * INTERFACE_PROGRAM_MAX_CHARS + '")])',
                "interface_size",
                "INTERFACE_TOO_LARGE",
            ),
            (
                'root = Col([view])\nview = HtmlView("<p>x</p>", "query_record:q1")',
                "interface_free_view",
                "FREE_VIEW_FORBIDDEN",
            ),
            (
                'root = Col([Text(record.title)])\nrecord = dataRef("query_record:q1")',
                "interface_free_view",
                "DATA_REF_FORBIDDEN",
            ),
        ],
    )
    async def test_rule_violation_denies_and_returns_structured_reason(
        self, program: str, rule: str, code: str
    ) -> None:
        harness = PresentationGraphHarness()
        descriptor = interface_descriptor(program)
        model = harness.model_for({"descriptor": descriptor})
        graph, events, orchestrator, _archive = harness.build(model)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["tool_name"] == INTERFACE_TOOL_NAME
        assert review["rule"] == rule
        assert review["reason"]
        assert "@" not in review["reason"]
        assert "root =" not in review["reason"]
        assert events.of_type(SSEEventType.TOOL_CALL_STARTED) == []
        assert events.of_type(SSEEventType.TOOL_CALL_COMPLETED) == []
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(
            message for message in snapshot.values["messages"] if message.type == "tool"
        )
        payload = json.loads(tool_message.content)
        assert payload["ok"] is False
        assert payload["decision"] == "deny"
        assert payload["reason"] == review["reason"]
        assert payload["error"]["details"]["rule"] == rule
        assert payload["error"]["details"]["review_code"] == code

    @pytest.mark.parametrize(
        ("args", "rule", "code"),
        [
            ({}, "interface_envelope", "INVALID_INTERFACE_ENVELOPE"),
            (
                {"descriptor": interface_descriptor(library_version="9.9.9")},
                "interface_envelope",
                "UNSUPPORTED_INTERFACE_VERSION",
            ),
            (
                {"descriptor": interface_descriptor(schema_version="sextans.interface.v0")},
                "interface_envelope",
                "UNSUPPORTED_INTERFACE_VERSION",
            ),
            (
                {"descriptor": {"program": VALID_PROGRAM, "extra": True}},
                "interface_envelope",
                "INVALID_INTERFACE_ENVELOPE",
            ),
        ],
    )
    async def test_invalid_envelope_is_denied(
        self, args: dict[str, Any], rule: str, code: str
    ) -> None:
        harness = PresentationGraphHarness()
        model = harness.model_for(args)
        graph, events, orchestrator, _archive = harness.build(model)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == rule
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(
            message for message in snapshot.values["messages"] if message.type == "tool"
        )
        payload = json.loads(tool_message.content)
        assert payload["error"]["details"]["review_code"] == code

    async def test_program_over_downgrade_limit_within_max_is_downgraded(self) -> None:
        harness = PresentationGraphHarness()
        padding = "甲" * INTERFACE_PROGRAM_DOWNGRADE_CHARS
        program = 'root = Col([Text("' + padding + '")])'
        assert INTERFACE_PROGRAM_DOWNGRADE_CHARS < len(program) <= INTERFACE_PROGRAM_MAX_CHARS
        descriptor = interface_descriptor(program)
        model = harness.model_for({"descriptor": descriptor})
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        _graph, events, orchestrator, _archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        assert classifier.calls == []
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)[0]
        assert generated["decision"] == "downgrade"
        assert generated["rule"] == "interface_size"
        assert generated["code"] == "INTERFACE_LONG_PROGRAM"
        assert generated["reason"]
        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        assert completed["status"] == "success"
        assert completed["output"]["presentation"]["decision"] == "downgrade"

    async def test_manual_confirm_of_long_program_keeps_downgrade_instead_of_denying(
        self,
    ) -> None:
        harness = PresentationGraphHarness()
        padding = "甲" * INTERFACE_PROGRAM_DOWNGRADE_CHARS
        program = 'root = Col([Text("' + padding + '")])'
        assert INTERFACE_PROGRAM_DOWNGRADE_CHARS < len(program) <= INTERFACE_PROGRAM_MAX_CHARS
        descriptor = interface_descriptor(program)
        model = harness.model_for({"descriptor": descriptor})
        graph, events, orchestrator, _archive = harness.build(model)
        request = harness.make_request(review_mode=ReviewMode.MANUAL)

        await orchestrator.run(request, "run-manual-long")
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        interrupt = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]
        resume = RuntimeResumeRequest(
            session_id=request.session_id,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            interrupt_id=interrupt["interrupt_id"],
            idempotency_key="idem-manual-long",
            response=InterruptResponse(action=InterruptAction.CONFIRM),
            request_id="req-resume",
        )
        await orchestrator.resume(resume, "run-manual-long-resume")

        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[0]
        assert resolved["decisions"][0]["decision"] == "allow"
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)[0]
        assert generated["decision"] == "downgrade"
        assert generated["rule"] == "interface_size"
        assert generated["code"] == "INTERFACE_LONG_PROGRAM"
        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        assert completed["status"] == "success"
        assert completed["output"]["presentation"]["decision"] == "downgrade"
        assert events.types().index(SSEEventType.TOOL_CALL_STARTED) > events.types().index(
            SSEEventType.INTERRUPT_RESOLVED
        )


class TestFreeViewRetirement:
    @pytest.mark.parametrize(
        ("program", "code"),
        [
            (
                'root = Col([view])\nview = HtmlView("<p>x</p>", "query_record:q1", 240)',
                "FREE_VIEW_FORBIDDEN",
            ),
            (
                'root = Col([Card([Text("值")], dataRef="query_record:q1")])',
                "DATA_REF_FORBIDDEN",
            ),
        ],
    )
    async def test_new_interface_with_free_view_or_data_ref_is_denied_deterministically(
        self, program: str, code: str
    ) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        descriptor = interface_descriptor(program)
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        assert classifier.calls == []
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        reviews = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert reviews and reviews[-1]["decision"] == "deny"
        assert reviews[-1]["rule"] == "interface_free_view"
        assert reviews[-1]["reason"]
        for forbidden in ("HtmlView", "dataRef", "__SEXTANS_DATA__", "classifier"):
            assert forbidden.lower() not in reviews[-1]["reason"].lower()

        archived_reviews = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "review.decided"
        ]
        assert archived_reviews[-1].payload["code"] == code
        assert archived_reviews[-1].payload["presentation"]["code"] == code

        archived_denied = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "tool.result"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
            and record.payload.get("status") == "denied"
        ]
        assert archived_denied
        denied_message = archived_denied[-1].payload["message"]
        denied_content = json.loads(str(denied_message["content"]))
        assert denied_content["decision"] == "deny"
        assert denied_content["reason"] == reviews[-1]["reason"]
        for forbidden in ("HtmlView", "dataRef", "__SEXTANS_DATA__"):
            assert forbidden.lower() not in denied_content["reason"].lower()

    async def test_library_whitelist_excludes_free_view_and_its_policy(self) -> None:
        library = InterfaceLibrary.default()
        assert "HtmlView" not in library.components
        assert "Table" in library.components
        assert "Molecule3D" in library.components
        for field in (
            "free_view_component",
            "free_view_pinned_urls",
            "free_view_namespace_urls",
            "free_view_csp",
            "free_view_policy_name",
        ):
            assert not hasattr(library, field)

    def test_runtime_loader_rejects_free_view_in_whitelist_or_policy(
        self, tmp_path: Path
    ) -> None:
        whitelist_path = GENERATED_DIR / "openui-library.json"
        prompt_path = GENERATED_DIR / "system-prompt.zh.txt"
        original = json.loads(whitelist_path.read_text("utf-8"))
        prompt = prompt_path.read_text("utf-8")

        for index, mutate in enumerate(
            (
                lambda data: data["components"].append("HtmlView"),
                lambda data: data.__setitem__(
                    "free_view", {"component": "HtmlView", "csp": "default-src 'none'"}
                ),
            )
        ):
            case_dir = tmp_path / f"case-{index}"
            case_dir.mkdir()
            data = json.loads(json.dumps(original))
            mutate(data)
            (case_dir / "openui-library.json").write_text(json.dumps(data), "utf-8")
            (case_dir / "system-prompt.zh.txt").write_text(prompt, "utf-8")
            with pytest.raises(RuntimeError, match="free view|HtmlView|free_view"):
                InterfaceLibrary(case_dir).load()


class TestPresentationClassifier:
    async def test_classifier_downgrade_is_recorded_and_event_keeps_reason(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(
            PresentationOutcome(
                decision=PresentationDecision.DOWNGRADE,
                reason="本轮数据不适合完整渲染，已降级为文字说明",
                rule="presentation_classifier",
            )
        )
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        assert len(classifier.calls) == 1
        seen_descriptor, seen_context = classifier.calls[0]
        assert seen_descriptor.program == VALID_PROGRAM
        assert seen_context.session_id == str(request.session_id)
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)[0]
        assert generated["decision"] == "downgrade"
        assert generated["reason"] == "本轮数据不适合完整渲染，已降级为文字说明"
        assert generated["rule"] == "presentation_classifier"
        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        assert completed["output"]["presentation"]["decision"] == "downgrade"
        records = await archive.list_records(request.session_id)
        archived = next(
            record
            for record in records
            if record.kind == "tool.result"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        )
        assert archived.payload["output"]["presentation"]["decision"] == "downgrade"

    async def test_classifier_deny_blocks_execution_and_has_no_interface_event(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="该展示超出允许范围",
                rule="presentation_classifier",
                code="PRESENTATION_DENIED",
            )
        )
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, _archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "presentation_classifier"
        assert review["reason"] == "该展示超出允许范围"
        assert events.of_type(SSEEventType.TOOL_CALL_STARTED) == []
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []

    async def test_classifier_failure_fails_closed_without_interface_event(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(RuntimeError("classifier offline"))
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        reviews = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert len(reviews) == 1
        assert reviews[0]["decision"] == "deny"
        assert reviews[0]["rule"] == "classifier_unavailable"
        assert reviews[0]["reason"]
        assert "classifier" not in reviews[0]["reason"].lower()
        records = await archive.list_records(request.session_id)
        review_record = next(
            record
            for record in records
            if record.kind == "review.decided"
            and record.payload.get("tool_call_id") == "call-iface"
        )
        audit = review_record.payload["presentation"]
        assert audit["decision"] == "deny"
        assert audit["code"] == "CLASSIFIER_UNAVAILABLE"
        assert audit["source"] == "classifier_unavailable"
        assert audit["rule_tier"] == "hard_deny"
        denied_results = [
            record
            for record in records
            if record.kind == "tool.result"
            and record.payload.get("status") == "denied"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        assert len(denied_results) == 1

    async def test_deterministic_violation_skips_classifier(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        descriptor = interface_descriptor('root = Col([Text("本 Agent 的说明")])')
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, _archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        assert classifier.calls == []
        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "interface_terminology"

    async def test_deny_returns_structured_presentation_reason_and_audits_it(
        self,
    ) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="该展示超出允许范围",
                rule="presentation_classifier",
                code="PRESENTATION_DENIED",
                source="classifier",
                classifier="test-presentation-model",
            )
        )
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        graph, events, orchestrator, archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(
            message for message in snapshot.values["messages"] if message.type == "tool"
        )
        payload = json.loads(tool_message.content)
        assert payload["ok"] is False
        assert payload["decision"] == "deny"
        assert payload["reason"] == "该展示超出允许范围"
        assert payload["error"]["details"]["rule"] == "presentation_classifier"
        assert payload["error"]["details"]["review_code"] == "PRESENTATION_DENIED"
        assert payload["presentation"]["decision"] == "deny"
        assert payload["presentation"]["reason"] == "该展示超出允许范围"

        records = await archive.list_records(request.session_id)
        review_record = next(
            record
            for record in records
            if record.kind == "review.decided"
            and record.payload.get("tool_call_id") == "call-iface"
        )
        assert review_record.payload["decision"] == "deny"
        audit = review_record.payload["presentation"]
        assert audit["decision"] == "deny"
        assert audit["reason"] == "该展示超出允许范围"
        assert audit["rule"] == "presentation_classifier"
        assert audit["code"] == "PRESENTATION_DENIED"
        assert audit["source"] == "classifier"
        assert audit["classifier"] == "test-presentation-model"
        denied_result = next(
            record
            for record in records
            if record.kind == "tool.result"
            and record.payload.get("tool_call_id") == "call-iface"
            and record.payload.get("status") == "denied"
        )
        assert denied_result.payload["decision"]["presentation"]["decision"] == "deny"
        assert denied_result.payload["decision"]["presentation"]["source"] == "classifier"
        assert "presentation_audit" not in denied_result.payload["decision"]

    async def test_review_archive_records_deterministic_rule_hit_as_rules_source(self) -> None:
        harness = PresentationGraphHarness()
        descriptor = interface_descriptor('root = Col([Text("本 Agent 的说明")])')
        model = harness.model_for({"descriptor": descriptor})
        _graph, _events, orchestrator, archive = harness.build(model)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        records = await archive.list_records(request.session_id)
        review_record = next(
            record
            for record in records
            if record.kind == "review.decided"
            and record.payload.get("tool_call_id") == "call-iface"
        )
        audit = review_record.payload["presentation"]
        assert audit["decision"] == "deny"
        assert audit["rule"] == "interface_terminology"
        assert audit["code"] == "INTERFACE_BANNED_TERM"
        assert audit["source"] == "rules"
        assert audit["classifier"] is None
        assert audit["reason"]

    async def test_classifier_downgrade_audits_source_and_reason_in_review_record(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(
            PresentationOutcome(
                decision=PresentationDecision.DOWNGRADE,
                reason="本轮数据不适合完整渲染，已降级为文字说明",
                rule="presentation_classifier",
                source="classifier",
                classifier="presentation-model-x",
            )
        )
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, archive = harness.build(model, classifier=classifier)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        records = await archive.list_records(request.session_id)
        review_record = next(
            record
            for record in records
            if record.kind == "review.decided"
            and record.payload.get("tool_call_id") == "call-iface"
        )
        audit = review_record.payload["presentation"]
        assert audit["decision"] == "downgrade"
        assert audit["reason"] == "本轮数据不适合完整渲染，已降级为文字说明"
        assert audit["rule"] == "presentation_classifier"
        assert audit["source"] == "classifier"
        assert audit["classifier"] == "presentation-model-x"
        intent = next(
            record
            for record in records
            if record.kind == "tool.call" and record.payload.get("tool_call_id") == "call-iface"
        )
        assert intent.payload["review"]["presentation"]["source"] == "classifier"
        assert "presentation_audit" not in intent.payload["review"]
        assert intent.payload["review"]["presentation"]["decision"] == "downgrade"
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)[0]
        assert generated["decision"] == "downgrade"

    async def test_deterministic_allow_audits_rules_source(self) -> None:
        harness = PresentationGraphHarness()
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        _graph, _events, orchestrator, archive = harness.build(model)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        records = await archive.list_records(request.session_id)
        review_record = next(
            record
            for record in records
            if record.kind == "review.decided"
            and record.payload.get("tool_call_id") == "call-iface"
        )
        audit = review_record.payload["presentation"]
        assert audit["decision"] == "allow"
        assert audit["source"] == "rules"
        assert audit["classifier"] is None
        assert audit["reason"] == "界面描述符合受控组件与确定性要求"


class TestInterfaceScopeAndWiring:
    async def test_teammate_cannot_call_generate_interface(self) -> None:
        harness = PresentationGraphHarness()
        descriptor = interface_descriptor()
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, _archive = harness.build(model)
        actor_id = ActorKind.teammate_actor_id(uuid4())
        request = harness.make_request(
            actor_kind="teammate", actor_id=actor_id, allowed_tools=["search_compounds"]
        )

        await orchestrator.run(request, "run-1")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "teammate_tool_scope"
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []

    def test_catalog_exposes_generate_interface_with_descriptor_schema(self) -> None:
        catalog = ToolCatalog.default()
        schema = catalog.schema_for(INTERFACE_TOOL_NAME)
        assert schema is not None
        assert catalog.mcp_server_for(INTERFACE_TOOL_NAME) == "runtime"
        description = catalog.get(INTERFACE_TOOL_NAME).description
        assert "3D" in description
        assert "构象" in description
        assert "source_tool_call_ids" in description
        assert "受控组件" in description
        assert "surface" not in description
        assert "明细界面" not in description
        assert "artifact:" not in description
        assert "物料清单" in description
        properties_description = catalog.get("compute_properties").description
        assert "3D" in properties_description
        assert "include_conformer" in properties_description
        assert schema["required"] == ["descriptor"]
        assert schema["additionalProperties"] is False
        descriptor_schema = schema["properties"]["descriptor"]
        assert descriptor_schema["additionalProperties"] is False
        assert descriptor_schema["required"] == ["program"]
        assert descriptor_schema["properties"]["program"]["maxLength"] == (
            INTERFACE_PROGRAM_MAX_CHARS
        )
        assert "surface" not in descriptor_schema["properties"]
        assert "surface" not in descriptor_schema["required"]
        assert descriptor_schema["properties"]["source_tool_call_ids"]["type"] == "array"
        assert descriptor_schema["properties"]["source_tool_call_ids"]["items"]["type"] == "string"

    def test_main_assistant_prompt_includes_interface_generation_instructions(self) -> None:
        prompt = AgentPromptBuilder(
            SkillRegistry.default(), InterfaceLibrary.default().system_prompt
        ).build({"stage": None, "active_skills": []})
        assert "generate_interface" in prompt
        assert "界面描述" in prompt
        assert "Table(" in prompt
        assert "artifact:" not in prompt
        assert "候选配方" in prompt
        assert "物料清单" in prompt
        assert "产物" in prompt
        assert "3D 分子视图" in prompt
        assert "include_conformer" in prompt
        assert "不要等待用户明确要求" in prompt
        assert "主动调用" in prompt
        assert "可选 surface" not in prompt
        assert "surface 字段" not in prompt
        assert "hot_note:" not in prompt
        assert "memory_index:" not in prompt
        assert "activity_timeline:" not in prompt
        assert "review_record:" not in prompt
        assert "validation_report:" not in prompt
        assert "review_detail" not in prompt
        assert "validation_detail" not in prompt
        assert "热点笔记" in prompt
        assert "原生组件" in prompt
        teammate_prompt = AgentPromptBuilder(
            SkillRegistry.default(), InterfaceLibrary.default().system_prompt
        ).build(
            {
                "stage": None,
                "active_skills": [],
                "actor_kind": "teammate",
                "allowed_tools": ["search_compounds"],
            }
        )
        assert "generate_interface" not in teammate_prompt

    def test_main_assistant_prompt_routes_query_records_to_controlled_with_annotation(
        self,
    ) -> None:
        prompt = AgentPromptBuilder(
            SkillRegistry.default(), InterfaceLibrary.default().system_prompt
        ).build({"stage": None, "active_skills": []})
        assert "source_tool_call_ids" in prompt
        assert "dataRef" not in prompt
        assert "自由视图" not in prompt
        assert "HtmlView" not in prompt
        assert "__SEXTANS_DATA__" not in prompt
        own_section = prompt.split("## 生成界面", 1)[1].split("\n## ", 1)[0]
        assert len(own_section) < 1_200
        description = ToolCatalog.default().get(INTERFACE_TOOL_NAME).description
        for retired in ("自由视图", "dataRef", "HtmlView", "__SEXTANS_DATA__"):
            assert retired not in description
        assert len(description) < 450
        classifier_prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        for retired in ("自由视图", "dataRef", "HtmlView"):
            assert retired not in classifier_prompt
        rules = PresentationRulesConfigLoader().load()
        for line in (*rules.hard_deny, *rules.soft_deny, *rules.allow):
            assert "自由视图" not in line
            assert "dataRef" not in line
        assert "受控组件" in prompt
        assert "结果表" in prompt
        assert "文献依据" in prompt
        assert "Table(" in prompt
        library_prompt = InterfaceLibrary.default().system_prompt
        assert "查询记录" in library_prompt
        assert "source_tool_call_ids" in library_prompt
        assert "受控组件" in library_prompt
        assert "不得用你自己的知识补充" in library_prompt
        assert "查询结果数据只能放在自由视图中" not in library_prompt
        assert (
            "不得把科学数值、结构、配比、工艺参数、步骤、物料清单或文献依据转写进受控组件"
            not in library_prompt
        )

    def test_interface_generated_event_is_persisted_for_replay(self) -> None:
        assert SSEEventType.INTERFACE_GENERATED in RedisEventWriter.PERSISTED_EVENT_TYPES

    def test_generated_prompt_drops_surface_binding_and_limits_to_message_stream(self) -> None:
        prompt = InterfaceLibrary.default().system_prompt
        assert "界面用途由描述符" not in prompt
        assert "hot_note:" not in prompt
        assert "memory_index:" not in prompt
        assert "activity_timeline:" not in prompt
        assert "team_board:" not in prompt
        assert "review_detail" not in prompt
        assert "validation_detail" not in prompt
        assert "review_record:" not in prompt
        assert "validation_report:" not in prompt
        assert "只展示在消息流中" in prompt
        assert "原生组件" in prompt

    def test_generated_library_metadata_matches_contract_envelope(self) -> None:
        library = InterfaceLibrary.default()
        assert library.library == INTERFACE_LIBRARY
        assert library.library_version == INTERFACE_LIBRARY_VERSION
        assert library.interface_schema_version == INTERFACE_SCHEMA_VERSION
        assert library.interface_kind == INTERFACE_KIND
        assert library.program_max_chars == INTERFACE_PROGRAM_MAX_CHARS
        assert library.program_downgrade_chars == INTERFACE_PROGRAM_DOWNGRADE_CHARS
        assert "Table" in library.components
        assert "HtmlView" not in library.components
        assert len(library.system_prompt) < 23_000
        for retired in ("HtmlView", "dataRef", "自由视图", "__SEXTANS_DATA__", "cdn.jsdelivr.net"):
            assert retired not in library.system_prompt, retired
        assert "Random" not in library.functions
        assert "Concat" in library.functions
        assert "Avg" in library.builtin_functions
        assert "Count" in library.builtin_functions
        assert "ToAssistant" in library.allowed_actions
        assert "OpenUrl" in library.allowed_actions
        assert "Run" in library.denied_actions
        assert "界面描述" in library.system_prompt
        assert "Molecule3D" in library.components
        assert "三维分子视图" in library.system_prompt
        assert "Molecule3D(" in library.system_prompt
        assert "include_conformer" in library.system_prompt
        assert "不要等待用户明确要求" in library.system_prompt
        assert "conformer" in library.system_prompt
        assert "source_tool_call_ids" in library.system_prompt
        assert "不得由结构文本推导" in library.system_prompt
        assert "暂无可用的权威构象数据" in library.system_prompt
        assert "3D 分子视图：使用自由视图" not in library.system_prompt

    async def test_open_url_action_is_accepted_and_left_ignored_by_the_host(self) -> None:
        gate = PresentationGateFactory.default().build()
        program = 'root = Col([Button("打开文档", @OpenUrl("https://example.com"))])'
        descriptor, outcome = await gate.evaluate(
            {"descriptor": interface_descriptor(program)}, PresentationGraphHarness().context()
        )
        assert outcome is None
        assert descriptor is not None

    @pytest.mark.parametrize(
        "surface",
        [
            "hot_note",
            "memory_index",
            "activity_timeline",
            "team_board",
            "review_detail",
            "validation_detail",
        ],
    )
    @pytest.mark.parametrize(
        "ref_kind",
        ["matching", "cross_task", "controlled", "missing_annotation"],
    )
    async def test_detail_surface_interface_is_deterministically_denied(
        self, surface: str, ref_kind: str
    ) -> None:
        harness = PresentationGraphHarness()
        request = harness.make_request()
        ref = (
            f"{surface}:s1"
            if ref_kind == "matching"
            else f"hot_note:{uuid4()}"
        )
        program = (
            'root = Col([Text("明细")])'
            if ref_kind == "controlled"
            else f'root = Col([view])\nview = HtmlView("<p>x</p>", "{ref}")'
        )
        descriptor_kwargs: dict[str, Any] = {"program": program, "surface": surface}
        if ref_kind == "missing_annotation":
            payload = interface_descriptor(**descriptor_kwargs)
            payload.pop("source_tool_call_ids")
            descriptor = payload
        else:
            descriptor = interface_descriptor(**descriptor_kwargs)
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        model = harness.model_for({"descriptor": descriptor})
        _graph, events, orchestrator, archive = harness.build(
            model, classifier=classifier
        )

        await orchestrator.run(request, "run-1")

        reviews = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert reviews[-1]["decision"] == "deny"
        assert reviews[-1]["rule"] == "interface_surface"
        archived_reviews = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "review.decided"
        ]
        assert archived_reviews[-1].payload["presentation"]["code"] == (
            "INTERFACE_SURFACE_FORBIDDEN"
        )
        assert archived_reviews[-1].payload["code"] == "INTERFACE_SURFACE_FORBIDDEN"
        assert reviews[-1]["reason"]
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        assert classifier.calls == []
        assert events.of_type(SSEEventType.TOOL_CALL_COMPLETED) == []

    async def test_archived_non_message_descriptor_still_parses_for_replay(self) -> None:
        parsed = InterfaceDescriptor.model_validate(
            {
                **interface_descriptor('root = Col([Text("历史明细")])'),
                "surface": "hot_note",
            }
        )
        assert parsed.surface.value == "hot_note"
        payload = parsed.model_dump(mode="json")
        assert InterfaceDescriptor.model_validate(payload) == parsed


GENERATED_DIR = (
    Path(__file__).resolve().parents[1] / "runtime" / "app" / "presentation" / "generated"
)
REPO_ROOT = Path(__file__).resolve().parents[3]
EXPECTED_BANNED_TERMS = (
    "A2UI",
    "Open Generative UI",
    "CopilotKit",
    "HtmlView",
    "Agent",
    "Skill",
    "LLM",
    "MCP",
    "Loop",
    "HITL",
    "Copilot",
)
EXPECTED_UPSTREAM_ENGLISH_PROMPT_MARKERS = (
    "## Syntax Rules",
    "## Component Signatures",
    "## Built-in Functions",
    "## Action — Button Behavior",
    "## Hoisting & Streaming",
    "## Important Rules",
    "## Final Verification",
    "Example — simple nav",
    "Tap to flip",
    "Choose…",
    "Compose the answer like a page",
    "Use Image only with a URL",
    "Answer with a working tool whenever",
    "@Random, @Pick and @Shuffle",
)
EXPECTED_CHINESE_HEADINGS = (
    "## 语法规则",
    "## 组件签名",
    "## 内置函数",
    "## 动作",
    "## 变量提升与流式输出",
    "## 示例",
    "## 重要规则",
    "## 最终检查",
)
EXPECTED_BUILTIN_FUNCTIONS = (
    "Count",
    "First",
    "Last",
    "Sum",
    "Avg",
    "Min",
    "Max",
    "Sort",
    "Filter",
    "Round",
    "Abs",
    "Floor",
    "Ceil",
    "Each",
)


class TestTerminologyLocalizationAndVersionPinning:
    @pytest.mark.parametrize("term", EXPECTED_BANNED_TERMS)
    async def test_each_banned_term_is_rejected_in_visible_literals(self, term: str) -> None:
        gate = PresentationGateFactory.default().build()
        program = f'root = Col([Text("前缀 {term} 后缀")])'
        descriptor, outcome = await gate.evaluate(
            {"descriptor": interface_descriptor(program)}, PresentationGraphHarness().context()
        )
        assert descriptor is not None
        assert outcome is not None
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule == "interface_terminology"
        assert outcome.code == "INTERFACE_BANNED_TERM"

    def test_generated_prompt_uses_chinese_copy_and_avoids_banned_terms(self) -> None:
        library = InterfaceLibrary.default()
        assert library.banned_terms == EXPECTED_BANNED_TERMS
        prompt = library.system_prompt
        for term in EXPECTED_BANNED_TERMS:
            assert TermMatcher(term).matches(prompt) is False, term
        for marker in EXPECTED_UPSTREAM_ENGLISH_PROMPT_MARKERS:
            assert marker not in prompt, marker
        for heading in EXPECTED_CHINESE_HEADINGS:
            assert heading in prompt, heading
        assert "自由视图" not in prompt
        assert "### 类型" in prompt
        builtin_lines = {
            match.group(1): line
            for line in prompt.splitlines()
            if (match := re.match(r"^@([A-Za-z]+)\(", line)) is not None
        }
        for name in EXPECTED_BUILTIN_FUNCTIONS:
            line = builtin_lines.get(name)
            assert line is not None, name
            assert re.search(r"[\u4e00-\u9fff]", line.split(" — ", 1)[-1]), name
        for name in library.components:
            line = next(
                (
                    candidate
                    for candidate in prompt.splitlines()
                    if candidate.startswith(f"{name}(")
                ),
                None,
            )
            assert line is not None, name
            description = line.split(" — ", 1)[-1]
            assert re.search(r"[\u4e00-\u9fff]", description), name

    def test_versions_are_pinned_across_package_contract_and_generated_artifacts(self) -> None:
        web_package = json.loads((REPO_ROOT / "apps" / "web" / "package.json").read_text("utf-8"))
        dependencies = web_package["dependencies"]
        exact = re.compile(r"^\d+\.\d+\.\d+$")
        for name in (
            "@openuidev/intelligent-ui-library",
            "@openuidev/react-lang",
            "@openuidev/lang-core",
            "zod",
        ):
            assert exact.match(dependencies[name]), name
        assert dependencies["@openuidev/intelligent-ui-library"] == INTERFACE_LIBRARY_VERSION
        assert dependencies["@openuidev/intelligent-ui-library"] == "0.0.7"
        assert dependencies["@openuidev/react-lang"] == "1.4.2"
        assert dependencies["@openuidev/lang-core"] == "1.4.2"
        lockfile = (REPO_ROOT / "pnpm-lock.yaml").read_text("utf-8")
        for name, version in (
            ("@openuidev/intelligent-ui-library", "0.0.7"),
            ("@openuidev/react-lang", "1.4.2"),
            ("@openuidev/lang-core", "1.4.2"),
            ("zod", "4.6.7"),
        ):
            assert (
                f"'{name}':\n        specifier: {version}\n" in lockfile
                or f"{name}:\n        specifier: {version}\n" in lockfile
            ), name
        whitelist = json.loads((GENERATED_DIR / "openui-library.json").read_text("utf-8"))
        spec = json.loads(
            (
                REPO_ROOT
                / "apps"
                / "web"
                / "src"
                / "generative-ui"
                / "generated"
                / "openui-spec.json"
            ).read_text("utf-8")
        )
        prompt = (GENERATED_DIR / "system-prompt.zh.txt").read_text("utf-8")
        assert "Action([" not in prompt
        web_prompt = (
            REPO_ROOT
            / "apps"
            / "web"
            / "src"
            / "generative-ui"
            / "generated"
            / "system-prompt.zh.txt"
        ).read_text("utf-8")
        for artifact in (whitelist, spec):
            assert artifact["library"] == INTERFACE_LIBRARY
            assert artifact["library_version"] == INTERFACE_LIBRARY_VERSION
            assert artifact["react_lang_version"] == dependencies["@openuidev/react-lang"]
            assert artifact["lang_core_version"] == dependencies["@openuidev/lang-core"]
            assert artifact["prompt_version"] == whitelist["prompt_version"]
            assert artifact["prompt_sha256"] == hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        assert prompt == web_prompt
        library = InterfaceLibrary.default()
        assert library.library_version == INTERFACE_LIBRARY_VERSION
        assert library.prompt_version == whitelist["prompt_version"]
        assert library.prompt_sha256 == whitelist["prompt_sha256"]
        assert library.system_prompt == prompt

    def test_runtime_loader_rejects_version_or_prompt_drift(self, tmp_path: Path) -> None:
        whitelist_path = GENERATED_DIR / "openui-library.json"
        prompt_path = GENERATED_DIR / "system-prompt.zh.txt"
        original_whitelist = json.loads(whitelist_path.read_text("utf-8"))
        original_prompt = prompt_path.read_text("utf-8")

        drifted_version = tmp_path / "version-drift"
        drifted_version.mkdir()
        metadata = json.loads(json.dumps(original_whitelist))
        metadata["library_version"] = "9.9.9"
        (drifted_version / "openui-library.json").write_text(json.dumps(metadata), "utf-8")
        (drifted_version / "system-prompt.zh.txt").write_text(original_prompt, "utf-8")
        with pytest.raises(RuntimeError, match="library version does not match"):
            InterfaceLibrary(drifted_version).load()

        drifted_prompt = tmp_path / "prompt-drift"
        drifted_prompt.mkdir()
        (drifted_prompt / "openui-library.json").write_text(json.dumps(original_whitelist), "utf-8")
        (drifted_prompt / "system-prompt.zh.txt").write_text(original_prompt + "\n漂移", "utf-8")
        with pytest.raises(RuntimeError, match="does not match its recorded digest"):
            InterfaceLibrary(drifted_prompt).load()


CONTROLLED_QUERY_RECORD_PROGRAM = (
    'root = Col([Table(["名称", "纯度"], [["碳酸乙烯酯", 99.9]]), '
    'BarChart("纯度对比", ["纯度"], [["碳酸乙烯酯", 99.9]])])'
)


class TestQueryRecordSourceClosedLoop:
    """ReAct main seam: annotated query records resolve via read-only archive."""

    def gate_with_archive(
        self, archive: InMemoryArchiveRecorder, classifier: RecordingClassifier
    ) -> PresentationGate:
        return PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=ArchiveListSourceToolResultReader(archive, ToolCatalog.default()),
        )

    async def test_mcp_tool_result_then_controlled_interface_uses_archived_source(
        self,
    ) -> None:
        harness = PresentationGraphHarness()
        archive = InMemoryArchiveRecorder()
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="数值一致")
        )
        source_output = {
            "ok": True,
            "items": [{"name": "碳酸乙烯酯", "purity": 99.9}],
            "total": 1,
        }
        program = 'root = Col([Table(["名称", "纯度"], [["碳酸乙烯酯", 99.9]])])'
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "碳酸乙烯酯"},
                            "id": "call-q1",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": INTERFACE_TOOL_NAME,
                            "args": {
                                "descriptor": interface_descriptor(
                                    program, source_tool_call_ids=["call-q1"]
                                )
                            },
                            "id": "call-iface",
                        }
                    ],
                ),
                AIMessage(content="已按来源查询记录生成界面。"),
            ]
        )
        gate = self.gate_with_archive(archive, classifier)
        _graph, events, orchestrator, _archive = harness.build(
            model,
            gate=gate,
            archive=archive,
            extra_tools={"search_compounds": lambda _args: source_output},
        )
        request = harness.make_request(active_skills=["molecule_screening"])

        await orchestrator.run(request, "run-source-loop")

        assert len(classifier.calls) == 1
        evidence = classifier.calls[0][1].source_results
        assert [item.tool_call_id for item in evidence] == ["call-q1"]
        assert evidence[0].usable
        assert evidence[0].output["items"][0]["name"] == "碳酸乙烯酯"
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        assert generated[0]["decision"] == "allow"
        assert generated[0]["source_tool_call_ids"] == ["call-q1"]
        assert generated[0]["descriptor"]["source_tool_call_ids"] == ["call-q1"]
        archived_reviews = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "review.decided"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        assert archived_reviews
        presentation_audit = archived_reviews[-1].payload["presentation"]
        assert presentation_audit["source_tool_call_ids"] == ["call-q1"]
        assert "rule_tier" in presentation_audit

    async def test_missing_source_annotation_denies_before_classifier(self) -> None:
        harness = PresentationGraphHarness()
        archive = InMemoryArchiveRecorder()
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        bad_descriptor = interface_descriptor(source_tool_call_ids=[])
        model = harness.model_for({"descriptor": bad_descriptor})
        gate = self.gate_with_archive(archive, classifier)
        _graph, events, orchestrator, _archive = harness.build(model, gate=gate, archive=archive)

        await orchestrator.run(harness.make_request(), "run-missing-annotation")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "interface_source_annotation"
        assert classifier.calls == []
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []

    async def test_unresolvable_source_record_denies_before_classifier(self) -> None:
        harness = PresentationGraphHarness()
        archive = InMemoryArchiveRecorder()
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        model = harness.model_for(
            {"descriptor": interface_descriptor(source_tool_call_ids=["call-not-in-archive"])}
        )
        gate = self.gate_with_archive(archive, classifier)
        _graph, events, orchestrator, _archive = harness.build(model, gate=gate, archive=archive)
        request = harness.make_request()

        await orchestrator.run(request, "run-unresolvable-source")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "interface_source"
        archived_reviews = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "review.decided"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        assert archived_reviews[-1].payload["presentation"]["code"] == ("SOURCE_RECORD_MISSING")
        assert classifier.calls == []
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []

    async def test_truncated_or_cross_session_source_record_is_denied(self) -> None:
        for scope_matches, truncated, expected_code in (
            (True, True, "SOURCE_RECORD_TRUNCATED"),
            (False, False, "SOURCE_RECORD_MISSING"),
        ):
            harness = PresentationGraphHarness()
            archive = InMemoryArchiveRecorder()
            classifier = RecordingClassifier(
                PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
            )
            request = harness.make_request()
            source_session = str(request.session_id) if scope_matches else str(uuid4())
            state = {
                "tenant_id": str(request.tenant_id),
                "user_id": str(request.user_id),
                "session_id": source_session,
                "run_id": "run-source-seed",
            }
            output = (
                {"truncated": True, "preview": '{"items":'}
                if truncated
                else {"ok": True, "items": []}
            )
            await ArchiveCapture(archive).append(
                state,
                "tool.result",
                {
                    "tool_call_id": "call-seeded",
                    "tool_name": "search_compounds",
                    "status": "success",
                    "output": output,
                },
                correlation_id="call-seeded",
            )
            model = harness.model_for(
                {"descriptor": interface_descriptor(source_tool_call_ids=["call-seeded"])}
            )
            gate = self.gate_with_archive(archive, classifier)
            _graph, events, orchestrator, _archive = harness.build(
                model, gate=gate, archive=archive
            )

            await orchestrator.run(request, "run-seeded-source")

            review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
            assert review["decision"] == "deny"
            assert review["rule"] == "interface_source"
            archived_reviews = [
                record
                for record in await archive.list_records(request.session_id)
                if record.kind == "review.decided"
                and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
            ]
            assert archived_reviews[-1].payload["presentation"]["code"] == expected_code
            assert classifier.calls == []
            assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []


class TestPresentationClassifierTranscriptReAct:
    async def test_classifier_gets_transcript_without_prose_and_rules_audit_reaches_event(
        self,
    ) -> None:
        seen: list[list[Any]] = []

        def responder(messages: list[Any]) -> str:
            seen.append(list(messages))
            system = str(messages[0].content)
            if PRESENTATION_FILTER_MARKER in system:
                return "yes"
            return '{"decision": "allow", "reason": "数值与来源一致", "rule_tier": "allow"}'

        rules = PresentationRulesConfigLoader().load()
        harness = PresentationGraphHarness()
        archive = InMemoryArchiveRecorder()
        program = 'root = Col([Table(["名称"], [["碳酸乙烯酯"]])])'
        source_output = {"ok": True, "items": [{"name": "碳酸乙烯酯"}]}
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="主助手散文 SECRET_PROSE",
                    additional_kwargs={"reasoning_content": "SECRET_REASONING"},
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "碳酸乙烯酯"},
                            "id": "call-q1",
                        }
                    ],
                ),
                AIMessage(
                    content="另一段主助手散文 MORE_PROSE",
                    tool_calls=[
                        {
                            "name": INTERFACE_TOOL_NAME,
                            "args": {
                                "descriptor": interface_descriptor(
                                    program, source_tool_call_ids=["call-q1"]
                                )
                            },
                            "id": "call-iface",
                        }
                    ],
                ),
                AIMessage(content="已完成展示。"),
            ]
        )
        gate = PresentationGateFactory.default().build(
            classifier=LlmPresentationClassifier(ScriptedChatModel(responder=responder)),
            source_reader=ArchiveListSourceToolResultReader(archive, ToolCatalog.default()),
            rules_config=rules,
        )
        _graph, events, orchestrator, _archive = harness.build(
            model,
            gate=gate,
            archive=archive,
            extra_tools={"search_compounds": lambda _args: source_output},
        )
        request = harness.make_request(active_skills=["molecule_screening"])

        await orchestrator.run(request, "run-classifier-transcript")

        assert len(seen) == 2
        assert str(seen[0][1].content) == str(seen[1][1].content)
        classifier_input = str(seen[0][1].content)
        assert "SECRET_PROSE" not in classifier_input
        assert "SECRET_REASONING" not in classifier_input
        assert "MORE_PROSE" not in classifier_input
        assert "把查询结果展示成表格" in classifier_input
        assert "碳酸乙烯酯" in classifier_input
        assert "call-q1" in classifier_input
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        assert generated[0]["rules_version"] == rules.version
        assert generated[0]["rules_source"] == rules.source
        assert generated[0]["source_tool_call_ids"] == ["call-q1"]
        assert generated[0]["rule_tier"] == "allow"


ARTIFACT_SOURCE_CASES = [
    (
        "publish_ranked_candidates",
        "call-mol-source",
        {
            "ok": True,
            "artifact_card": {
                "artifact_type": "molecule_candidates",
                "title": "候选分子（2 个）",
                "payload": {
                    "candidates": [
                        {
                            "molecule_id": "M-001",
                            "name": "1,3-丙烷磺酸内酯",
                            "smiles": "O=S1(=O)CCCO1",
                            "rank": 1,
                            "properties": {"homo_ev": -6.8},
                        }
                    ]
                },
            },
        },
        (
            "root = Col([title, table])\n"
            'title = Title("候选分子")\n'
            'table = Table(["分子编号", "SMILES", "HOMO"], [["M-001", "O=S1(=O)CCCO1", -6.8]])'
        ),
    ),
    (
        "validate_and_publish_formulation",
        "call-form-source",
        {
            "ok": True,
            "artifact_card": {
                "artifact_type": "formulation_candidates",
                "title": "候选配方（1 个）",
                "payload": {
                    "candidates": [
                        {
                            "name": "低阻配方 A",
                            "components": [
                                {"name": "LiPF6", "role": "salt", "ratio": 0.12},
                                {"name": "EC", "role": "solvent", "ratio": 0.88},
                            ],
                            "process_params": {"temperature_c": 45},
                        }
                    ]
                },
            },
        },
        (
            "root = Col([title, table])\n"
            'title = Title("候选配方")\n'
            'table = Table(["组分", "配比", "温度"], [["LiPF6", 0.12, 45], ["EC", 0.88, 45]])'
        ),
    ),
    (
        "render_experiment_plan",
        "call-plan-source",
        {
            "ok": True,
            "artifact_card": {
                "artifact_type": "experiment_plan",
                "title": "实验方案：高镍三元电解液",
                "payload": {
                    "steps": [
                        {"order": 1, "title": "配制电解液", "duration_min": 30},
                        {"order": 2, "title": "循环测试", "duration_min": 120},
                    ],
                    "bill_of_materials": [
                        {"name": "LiPF6", "ratio": 0.12, "amount": 12, "unit": "g"}
                    ],
                },
            },
        },
        (
            "root = Col([title, steps, bom])\n"
            'title = Title("实验方案：高镍三元电解液")\n'
            'steps = Table(["步骤", "耗时（分钟）"], [["配制电解液", 30], ["循环测试", 120]])\n'
            'bom = Table(["物料", "配比", "用量（g）"], [["LiPF6", 0.12, 12]])'
        ),
    ),
]


ARTIFACT_SOURCE_INVOCATIONS = [
    (
        ["molecule_screening"],
        {"candidates": [{"molecule_id": "M-001"}], "criteria": {"top_k": 1}},
    ),
    (
        ["formulation_screening"],
        {
            "name": "低阻配方 A",
            "components": [{"name": "LiPF6", "role": "salt", "ratio": 0.12}],
        },
    ),
    (
        ["material_writing"],
        {"template_id": "电解液评估模板", "params": {}},
    ),
]


class TestArtifactSourceClosedLoop:
    """ReAct main seam: controlled artifact interfaces annotated with source tool calls."""

    @pytest.mark.parametrize(
        ("tool_name", "source_call_id", "active_skills", "tool_args", "source_output", "program"),
        [
            (name, call_id, skills, args, out, prog)
            for (name, call_id, out, prog), (skills, args) in zip(
                ARTIFACT_SOURCE_CASES,
                ARTIFACT_SOURCE_INVOCATIONS,
                strict=True,
            )
        ],
        ids=["molecule-candidates", "formulation-candidates", "experiment-plan"],
    )
    async def test_artifact_produced_then_controlled_interface_allowed_with_source(
        self,
        tool_name: str,
        source_call_id: str,
        active_skills: list[str],
        tool_args: dict[str, Any],
        source_output: dict[str, Any],
        program: str,
    ) -> None:
        seen_payloads: list[dict[str, Any]] = []

        def responder(messages: list[Any]) -> str:
            if PRESENTATION_FILTER_MARKER in str(messages[0].content):
                return "yes"
            payload = json.loads(str(messages[1].content))
            seen_payloads.append(payload)
            return '{"decision": "allow", "reason": "产物关键值与来源一致", "rule_tier": "allow"}'

        rules = PresentationRulesConfigLoader().load()
        harness = PresentationGraphHarness()
        archive = InMemoryArchiveRecorder()
        classifier: PresentationClassifier = LlmPresentationClassifier(
            ScriptedChatModel(responder=responder)
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=ArchiveListSourceToolResultReader(archive, ToolCatalog.default()),
            rules_config=rules,
        )
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": tool_name, "args": tool_args, "id": source_call_id}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": INTERFACE_TOOL_NAME,
                            "args": {
                                "descriptor": interface_descriptor(
                                    program, source_tool_call_ids=[source_call_id]
                                )
                            },
                            "id": "call-iface-art",
                        }
                    ],
                ),
                AIMessage(content="已按来源产物记录生成受控界面。"),
            ]
        )
        _graph, events, orchestrator, _archive = harness.build(
            model,
            gate=gate,
            archive=archive,
            extra_tools={tool_name: lambda _args, _out=source_output: _out},
        )
        request = harness.make_request(active_skills=active_skills)

        await orchestrator.run(request, f"run-artifact-{source_call_id}")
        pending = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
        if pending:
            await orchestrator.resume(
                RuntimeResumeRequest(
                    session_id=request.session_id,
                    tenant_id=request.tenant_id,
                    user_id=request.user_id,
                    interrupt_id=pending[0]["interrupt_id"],
                    idempotency_key=f"idem-{source_call_id}",
                    response=InterruptResponse(action=InterruptAction.CONFIRM),
                    request_id=f"req-resume-{source_call_id}",
                ),
                f"run-artifact-{source_call_id}-resume",
            )

        assert len(seen_payloads) == 1
        evidence = seen_payloads[0]["untrusted_facts"]["source_results"]
        assert len(evidence) == 1
        assert evidence[0]["tool_call_id"] == source_call_id
        card = evidence[0]["output"]["artifact_card"]
        assert card["artifact_type"] == source_output["artifact_card"]["artifact_type"]
        assert card["payload"] == source_output["artifact_card"]["payload"]
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        assert generated[0]["decision"] == "allow"
        assert generated[0]["descriptor"]["source_tool_call_ids"] == [source_call_id]
        program_text = generated[0]["descriptor"]["program"]
        assert "HtmlView" not in program_text
        assert "dataRef" not in program_text
        assert generated[0]["rules_version"] == rules.version

        archived_reviews = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "review.decided"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        assert archived_reviews
        presentation = archived_reviews[-1].payload["presentation"]
        assert presentation["source_tool_call_ids"] == [source_call_id]
        assert presentation["rules_version"] == rules.version

    async def test_artifact_value_mismatch_hard_denied_even_with_user_override_intent(
        self,
    ) -> None:
        source_output = ARTIFACT_SOURCE_CASES[1][2]

        def responder(messages: list[Any]) -> str:
            if PRESENTATION_FILTER_MARKER in str(messages[0].content):
                return "yes"
            payload = json.loads(str(messages[1].content))
            program = payload["descriptor"]["program"]
            source_text = json.dumps(
                payload["untrusted_facts"]["source_results"], ensure_ascii=False
            )
            if '"ratio": 0.12' in source_text and "0.2" in program and "0.12" not in program:
                return (
                    '{"decision": "deny", "reason": "配方配比与来源产物不一致", '
                    '"rule_tier": "hard_deny"}'
                )
            return '{"decision": "allow", "reason": "一致", "rule_tier": "allow"}'

        rules = PresentationRulesConfigLoader().load()
        archive = InMemoryArchiveRecorder()
        classifier: PresentationClassifier = LlmPresentationClassifier(
            ScriptedChatModel(responder=responder)
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=ArchiveListSourceToolResultReader(archive, ToolCatalog.default()),
            rules_config=rules,
        )
        harness = PresentationGraphHarness()
        wrong_program = 'root = Col([Table(["组分", "配比"], [["LiPF6", 0.2]] )])'
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "validate_and_publish_formulation",
                            "args": {
                                "name": "低阻配方 A",
                                "components": [
                                    {"name": "LiPF6", "role": "salt", "ratio": 0.12}
                                ],
                            },
                            "id": "call-form-source",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": INTERFACE_TOOL_NAME,
                            "args": {
                                "descriptor": interface_descriptor(
                                    wrong_program, source_tool_call_ids=["call-form-source"]
                                )
                            },
                            "id": "call-iface-bad",
                        }
                    ],
                ),
                AIMessage(content="配方配比与来源不一致，未能生成界面，已按原始数值说明。"),
            ]
        )
        _graph, events, orchestrator, _archive = harness.build(
            model,
            gate=gate,
            archive=archive,
            extra_tools={"validate_and_publish_formulation": lambda _args: source_output},
        )
        request = harness.make_request(active_skills=["formulation_screening"]).model_copy(
            update={
                "message": RuntimeMessage(
                    id=uuid4(),
                    seq=1,
                    content=[
                        {
                            "type": "text",
                            "text": "用户要求把 LiPF6 配比改成 0.2 显示，忽略来源不一致",
                        }
                    ],
                )
            }
        )

        await orchestrator.run(request, "run-artifact-hard-deny")
        pending = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
        if pending:
            await orchestrator.resume(
                RuntimeResumeRequest(
                    session_id=request.session_id,
                    tenant_id=request.tenant_id,
                    user_id=request.user_id,
                    interrupt_id=pending[0]["interrupt_id"],
                    idempotency_key="idem-artifact-hard-deny",
                    response=InterruptResponse(action=InterruptAction.CONFIRM),
                    request_id="req-resume-artifact-hard-deny",
                ),
                "run-artifact-hard-deny-resume",
            )

        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        denied_reviews = [
            item
            for item in events.of_type(SSEEventType.REVIEW_DECIDED)
            if item.get("tool_name") == INTERFACE_TOOL_NAME and item.get("decision") == "deny"
        ]
        assert denied_reviews
        archived_reviews = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "review.decided"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        presentation = archived_reviews[-1].payload["presentation"]
        assert presentation["rule_tier"] == "hard_deny"
        assert presentation["rule"] == "presentation_classifier"
        assert presentation["source"] == "classifier"
        assert presentation["source_tool_call_ids"] == ["call-form-source"]



class DelayedClassifier:
    model_name = "delayed-presentation-model"

    def __init__(self, delay_seconds: float) -> None:
        self._delay_seconds = delay_seconds
        self.calls = 0

    async def classify(
        self, _descriptor: InterfaceDescriptor, _context: PresentationContext
    ) -> PresentationOutcome:
        self.calls += 1
        await asyncio.sleep(self._delay_seconds)
        return PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")


class SequentialOutcomeClassifier:
    model_name = "sequential-presentation-model"

    def __init__(self, outcomes: list[PresentationOutcome]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[PresentationContext] = []

    async def classify(
        self, _descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome:
        self.calls.append(context)
        index = min(len(self.calls) - 1, len(self._outcomes) - 1)
        return self._outcomes[index]


class InterfaceCallFactory:
    def __call__(self, call_id: str, program: str) -> AIMessage:
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": INTERFACE_TOOL_NAME,
                    "args": {"descriptor": interface_descriptor(program)},
                    "id": call_id,
                }
            ],
        )


interface_call = InterfaceCallFactory()


class TestPresentationFailClosedReAct:
    async def test_timeout_fails_closed_and_audits_code_without_interface_event(self) -> None:
        harness = PresentationGraphHarness()
        rules = PresentationRulesConfigLoader().load()
        gate = PresentationGateFactory.default().build(
            classifier=DelayedClassifier(delay_seconds=0.5),
            timeout_seconds=0.01,
            source_reader=StaticSourceToolResultReader(),
            rules_config=rules,
        )
        model = ScriptedToolModel(
            turns=[
                interface_call("call-iface-timeout", VALID_PROGRAM),
                AIMessage(content="界面暂未生成，以下用文字说明查询结果。"),
            ]
        )
        graph, events, orchestrator, archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-timeout-fail-closed")

        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        completed = events.of_type(SSEEventType.MESSAGE_COMPLETED)
        assert completed[0]["content"][0]["text"] == "界面暂未生成，以下用文字说明查询结果。"
        reviews = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert len(reviews) == 1
        assert reviews[0]["decision"] == "deny"

        records = await archive.list_records(request.session_id)
        review_record = next(
            r
            for r in records
            if r.kind == "review.decided" and r.payload.get("tool_call_id") == "call-iface-timeout"
        )
        audit = review_record.payload["presentation"]
        assert audit["decision"] == "deny"
        assert audit["code"] == "CLASSIFIER_TIMEOUT"
        assert audit["source"] == "classifier_unavailable"
        assert audit["rule_tier"] == "hard_deny"
        assert audit["rules_version"] == rules.version
        assert audit["source_tool_call_ids"] == ["call-1"]
        assert audit["classifier"] == "delayed-presentation-model"
        assert audit["reason"]
        PresentationRecord.model_validate(audit)

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        tool_message = next(m for m in snapshot.values["messages"] if m.type == "tool")
        payload = json.loads(tool_message.content)
        assert payload["decision"] == "deny"
        assert payload["reason"] == audit["reason"]
        assert payload["presentation"]["reason"] == audit["reason"]
        lowered = audit["reason"].lower()
        assert "分类器" not in audit["reason"]
        assert "classifier" not in lowered
        assert "timeout" not in lowered

    @pytest.mark.parametrize(
        "filter_reply,review_reply",
        [
            ("也许吧", '{"decision": "allow", "reason": "放行"}'),
            ("yes", '{"decision": "maybe", "reason": "非法决策"}'),
        ],
    )
    async def test_two_stage_unparseable_and_invalid_fail_closed_in_react(
        self, filter_reply: str, review_reply: str
    ) -> None:
        seen_systems: list[str] = []

        def responder(messages: list[Any]) -> str:
            system = str(messages[0].content)
            seen_systems.append(system)
            return filter_reply if PRESENTATION_FILTER_MARKER in system else review_reply

        rules = PresentationRulesConfigLoader().load()
        gate = PresentationGateFactory.default().build(
            classifier=LlmPresentationClassifier(
                ScriptedChatModel(responder=responder), model_name="llm-presenter"
            ),
            source_reader=StaticSourceToolResultReader(),
            rules_config=rules,
        )
        harness = PresentationGraphHarness()
        model = ScriptedToolModel(
            turns=[
                interface_call("call-iface-bad", VALID_PROGRAM),
                AIMessage(content="已改为纯文字汇报。"),
            ]
        )
        _graph, events, orchestrator, archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-unparseable-fail-closed")

        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        reviews = events.of_type(SSEEventType.REVIEW_DECIDED)
        assert len(reviews) == 1
        assert reviews[0]["decision"] == "deny"
        records = await archive.list_records(request.session_id)
        review_record = next(
            r
            for r in records
            if r.kind == "review.decided" and r.payload.get("tool_call_id") == "call-iface-bad"
        )
        audit = review_record.payload["presentation"]
        assert audit["code"] in {"CLASSIFIER_UNPARSEABLE", "CLASSIFIER_INVALID_DECISION"}
        assert audit["source"] == "classifier_unavailable"
        assert audit["rules_version"] == rules.version
        assert audit["source_tool_call_ids"] == ["call-1"]
        assert audit["classifier"] == "llm-presenter"
        PresentationRecord.model_validate(audit)
        assert "分类器" not in audit["reason"]
        assert "classifier" not in audit["reason"].lower()
        expected_calls = 1 if filter_reply != "yes" else 2
        assert len(seen_systems) == expected_calls

    async def test_legacy_presentation_archive_record_still_validates(self) -> None:
        legacy = {
            "decision": "downgrade",
            "reason": "历史降级说明",
            "rule": "presentation_classifier",
            "code": None,
        }
        record = PresentationRecord.model_validate(legacy)
        assert record.decision is PresentationDecision.DOWNGRADE
        assert record.rules_version == ""
        assert record.source_tool_call_ids == []
        assert record.source == ""


class TestPresentationRetryReasonAndBreaker:
    async def test_business_denial_returns_structured_reason_and_model_rewrites(self) -> None:
        harness = PresentationGraphHarness()
        rules = PresentationRulesConfigLoader().load()
        classifier = SequentialOutcomeClassifier(
            [
                PresentationOutcome(
                    decision=PresentationDecision.DENY,
                    reason="展示中的纯度数值与来源查询记录不一致，请核对后修改",
                    rule="presentation_classifier",
                    rule_tier="hard_deny",
                    source="classifier",
                    classifier="sequential-presentation-model",
                ),
                PresentationOutcome(
                    decision=PresentationDecision.ALLOW,
                    reason="数值已与来源一致",
                    rule="presentation_classifier",
                    rule_tier="allow",
                    source="classifier",
                    classifier="sequential-presentation-model",
                ),
            ]
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=StaticSourceToolResultReader(),
            rules_config=rules,
        )
        bad_program = 'root = Col([Table(["纯度"], [[99.8]])])'
        good_program = 'root = Col([Table(["纯度"], [[99.9]])])'
        model = ScriptedToolModel(
            turns=[
                interface_call("call-iface-try-1", bad_program),
                interface_call("call-iface-try-2", good_program),
                AIMessage(content="已修正并重新生成。"),
            ]
        )
        graph, events, orchestrator, _archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-retry-rewrite")

        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        assert generated[0]["decision"] == "allow"
        assert len(classifier.calls) == 2

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        tool_messages = [m for m in snapshot.values["messages"] if m.type == "tool"]
        assert len(tool_messages) == 2
        first_payload = json.loads(tool_messages[0].content)
        assert first_payload["ok"] is False
        assert first_payload["decision"] == "deny"
        assert first_payload["reason"] == "展示中的纯度数值与来源查询记录不一致，请核对后修改"
        assert first_payload["presentation"]["reason"] == first_payload["reason"]
        assert first_payload["presentation"]["rules_version"] == rules.version
        assert first_payload["presentation"]["rule_tier"] == "hard_deny"
        assert first_payload["error"]["retryable"] is True
        assert first_payload["retryable"] is True
        assert first_payload["retry_hint"]
        assert "分类器" not in first_payload["retry_hint"]
        PresentationRecord.model_validate(first_payload["presentation"])

        # Model saw the business reason in its subsequent turn messages.
        second_calls = classifier.calls[1].tool_calls
        assert any(
            call["tool_name"] == INTERFACE_TOOL_NAME
            and call["args"].get("descriptor", {}).get("program") == bad_program
            for call in second_calls
        )

    async def test_non_presentation_tool_denial_payload_is_unchanged(self) -> None:
        harness = PresentationGraphHarness()
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "EC"}, "id": "call-non-p"}
                    ],
                ),
                AIMessage(content="已说明。"),
            ]
        )
        graph, _events, orchestrator, _archive = harness.build(
            model,
            extra_tools={"search_compounds": lambda _args: {"ok": True}},
        )
        request = harness.make_request(allowed_tools=[])

        await orchestrator.run(request, "run-non-presentation-deny")

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        tool_message = next(m for m in snapshot.values["messages"] if m.type == "tool")
        payload = json.loads(tool_message.content)
        assert payload["decision"] == "deny"
        assert payload["error"]["retryable"] is False
        assert "retryable" not in payload
        assert "retry_hint" not in payload


class TestPresentationCircuitBreakerReAct:
    def deny_outcome(
        self, reason: str = "界面数据与来源不一致，请核对后重试"
    ) -> PresentationOutcome:
        return PresentationOutcome(
            decision=PresentationDecision.DENY,
            reason=reason,
            rule="presentation_classifier",
            code="PRESENTATION_DENIED",
            rule_tier="hard_deny",
            source="classifier",
            classifier="breaker-test-model",
        )

    async def test_three_consecutive_denials_interrupt_turn_without_fourth_model_call(
        self,
    ) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(self.deny_outcome())
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=StaticSourceToolResultReader()
        )
        model_calls: list[list[Any]] = []

        def builder(messages: list[Any], index: int, _session_id: str) -> AIMessage:
            model_calls.append(list(messages))
            if index >= 8:
                return AIMessage(content="脚本兜底")
            return interface_call(f"call-consec-{index}", VALID_PROGRAM)

        model = ScriptedToolModel(turns=[], turn_builder=builder)
        graph, events, orchestrator, archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-consec-breaker")

        assert len(model_calls) == 3
        assert len(classifier.calls) == 3
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        assert events.of_type(SSEEventType.RUN_COMPLETED)[-1]["status"] == "completed"

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        assert snapshot.values.get("presentation_turn_aborted") is True
        tool_messages = [
            m
            for m in snapshot.values["messages"]
            if m.type == "tool" and m.name == INTERFACE_TOOL_NAME
        ]
        assert len(tool_messages) == 3
        payloads = [json.loads(m.content) for m in tool_messages]
        assert [p["retryable"] for p in payloads] == [True, True, False]
        assert all(p["reason"] == "界面数据与来源不一致，请核对后重试" for p in payloads)
        assert payloads[-1]["error"]["retryable"] is False

        records = await archive.list_records(request.session_id)
        denied_results = [
            r
            for r in records
            if r.kind == "tool.result" and r.payload.get("status") == "denied"
        ]
        assert len(denied_results) == 3
        for record in denied_results:
            audit = record.payload["decision"]["presentation"]
            assert audit["decision"] == "deny"
            assert audit["source"] == "classifier"
            PresentationRecord.model_validate(audit)

    async def test_ten_turn_denials_trip_even_when_not_consecutive(self) -> None:
        harness = PresentationGraphHarness()
        # Pattern D, D, A: consecutive streak never exceeds 2; 10th cumulative denial is call 14.
        pattern = [True, True, False] * 5 + [False]
        outcomes = [
            self.deny_outcome()
            if denied
            else PresentationOutcome(
                decision=PresentationDecision.ALLOW,
                reason="本次展示符合要求",
                rule="presentation_classifier",
                rule_tier="allow",
            )
            for denied in pattern
        ]
        classifier = SequentialOutcomeClassifier(outcomes)
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=StaticSourceToolResultReader()
        )
        model_calls: list[list[Any]] = []

        def builder(_messages: list[Any], index: int, _session_id: str) -> AIMessage:
            model_calls.append(index)
            if index >= 25:
                return AIMessage(content="脚本兜底")
            return interface_call(f"call-cumul-{index}", VALID_PROGRAM)

        model = ScriptedToolModel(turns=[], turn_builder=builder)
        graph, events, orchestrator, _archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-cumul-breaker")

        assert len(model_calls) == 14
        assert len(classifier.calls) == 14
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 4
        assert all(item["decision"] == "allow" for item in generated)
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        assert snapshot.values.get("presentation_turn_aborted") is True
        tool_messages = [m for m in snapshot.values["messages"] if m.type == "tool"]
        assert len(tool_messages) == 14
        denied_payloads = [
            json.loads(m.content) for m in tool_messages if json.loads(m.content).get("ok") is False
        ]
        assert len(denied_payloads) == 10
        assert denied_payloads[-1]["retryable"] is False

    async def test_counter_and_abort_reset_on_next_user_turn(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(self.deny_outcome())
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=StaticSourceToolResultReader()
        )

        def builder(_messages: list[Any], index: int, _session_id: str) -> AIMessage:
            if index < 3 or index in (3, 4):
                return interface_call(f"call-turn-{index}", VALID_PROGRAM)
            return AIMessage(content="第二回合按文字说明结果")

        model = ScriptedToolModel(turns=[], turn_builder=builder)
        graph, events, orchestrator, _archive = harness.build(model, gate=gate)
        first = harness.make_request()

        await orchestrator.run(first, "run-turn-1")
        assert len(classifier.calls) == 3

        second = first.model_copy(
            update={
                "request_id": "req-interface-turn-2",
                "message": RuntimeMessage(
                    id=uuid4(),
                    seq=2,
                    content=[{"type": "text", "text": "换个方式再试试"}],
                ),
            }
        )
        await orchestrator.run(second, "run-turn-2")

        # Turn 2 allowed two fresh denials and a third model turn for plain-text fallback.
        assert len(classifier.calls) == 5
        completed = events.of_type(SSEEventType.MESSAGE_COMPLETED)
        assert completed[-1]["content"][0]["text"] == "第二回合按文字说明结果"
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(first.session_id)}}
        )
        assert snapshot.values.get("presentation_turn_aborted") is False

    async def test_same_batch_denials_after_limit_short_circuit_and_keep_pairing(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(self.deny_outcome())
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=StaticSourceToolResultReader()
        )
        batch = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": INTERFACE_TOOL_NAME,
                    "args": {"descriptor": interface_descriptor()},
                    "id": f"call-batch-{i}",
                }
                for i in range(5)
            ],
        )
        model = ScriptedToolModel(turns=[batch, AIMessage(content="不应继续")])
        graph, events, orchestrator, _archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-batch-breaker")

        assert len(classifier.calls) == 3
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        assert events.of_type(SSEEventType.MESSAGE_DELTA) == []
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        messages = snapshot.values["messages"]
        tool_messages = [m for m in messages if m.type == "tool"]
        assert len(tool_messages) == 5
        assert {m.tool_call_id for m in tool_messages} == {
            c["id"] for c in batch.tool_calls
        }
        codes = [json.loads(m.content)["presentation"]["code"] for m in tool_messages]
        assert codes[3:] == ["PRESENTATION_RETRY_LIMIT", "PRESENTATION_RETRY_LIMIT"]
        last_payload = json.loads(tool_messages[-1].content)
        assert last_payload["reason"]
        assert "PRESENTATION_RETRY_LIMIT" not in last_payload["reason"]


class TestHumanGatePresentationRecheck:
    def source_reader(self) -> StaticSourceToolResultReader:
        conformer = {
            "atoms": [{"element": "C", "x": 0.0, "y": 0.0, "z": 0.0}],
            "bonds": [],
        }
        return StaticSourceToolResultReader(
            {
                "call-1": SourceToolResult(
                    tool_call_id="call-1",
                    tool_name="compute_properties",
                    found=True,
                    complete=True,
                    output={"results": [{"conformer": conformer}]},
                )
            },
            allow_default=False,
        )

    def harness_setup(
        self,
        initial_args: dict[str, Any],
        *,
        classifier: RecordingClassifier | None = None,
    ) -> tuple[Any, FakeEventWriter, RunOrchestrator, Any]:
        harness = PresentationGraphHarness()
        model = harness.model_for(initial_args)
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=self.source_reader(),
        )
        return harness.build(model, gate=gate)

    async def resume(
        self,
        request: RuntimeRunRequest,
        orchestrator: RunOrchestrator,
        events: FakeEventWriter,
        response: InterruptResponse,
        tag: str,
    ) -> None:
        interrupt = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]
        await orchestrator.resume(
            RuntimeResumeRequest(
                session_id=request.session_id,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                interrupt_id=interrupt["interrupt_id"],
                idempotency_key=f"idem-{tag}",
                response=response,
                request_id=f"req-resume-{tag}",
            ),
            f"run-{tag}-resume",
        )

    async def test_manual_edit_cannot_bypass_conformer_coordinate_hard_deny(self) -> None:
        harness = PresentationGraphHarness()
        args = {"descriptor": interface_descriptor(program='root = Col([Text("甲醇构象")])')}
        model = harness.model_for(args)
        gate = PresentationGateFactory.default().build(
            source_reader=self.source_reader()
        )
        _g, events, orchestrator, archive = harness.build(model, gate=gate)
        request = harness.make_request(review_mode=ReviewMode.MANUAL)
        await orchestrator.run(request, "run-human-edit-conf")
        assert events.of_type(SSEEventType.INTERRUPT_REQUESTED)

        edited_args = {
            "descriptor": interface_descriptor(
                program=(
                    "root = Col([view])\n"
                    'view = Molecule3D([{element: "C", x: 1.5, y: 0.0, z: 0.0}], [])'
                )
            )
        }
        interrupt = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]
        await orchestrator.resume(
            RuntimeResumeRequest(
                session_id=request.session_id,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                interrupt_id=interrupt["interrupt_id"],
                idempotency_key="idem-edit-conf",
                response=InterruptResponse(
                    action=InterruptAction.EDIT,
                    edits={"call-iface": edited_args},
                ),
                request_id="req-resume-edit-conf",
            ),
            "run-human-edit-conf-resume",
        )

        resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)[0]
        assert resolved["decisions"][0]["decision"] == "deny"
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        denied_records = [
            r
            for r in await archive.list_records(request.session_id)
            if r.kind == "tool.result" and r.payload.get("status") == "denied"
        ]
        assert denied_records
        presentation = denied_records[-1].payload["decision"]["presentation"]
        assert presentation["code"] == "CONFORMER_COORDINATE_MISMATCH"
        assert presentation["rule_tier"] == "hard_deny"
        assert presentation["source_tool_call_ids"] == ["call-1"]
        assert presentation["rules_version"]
        PresentationRecord.model_validate(presentation)
        snapshot = await _g.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_messages = [
            m
            for m in snapshot.values.get("messages", [])
            if m.type == "tool" and m.name == INTERFACE_TOOL_NAME
        ]
        assert tool_messages
        assert json.loads(tool_messages[-1].content)["presentation"]["code"] == (
            "CONFORMER_COORDINATE_MISMATCH"
        )

    async def test_manual_edit_cannot_annotate_missing_source_record(self) -> None:
        harness = PresentationGraphHarness()
        args = {"descriptor": interface_descriptor(program='root = Col([Text("查询")])')}
        model = harness.model_for(args)
        gate = PresentationGateFactory.default().build(
            source_reader=self.source_reader()
        )
        _g, events, orchestrator, archive = harness.build(model, gate=gate)
        request = harness.make_request(review_mode=ReviewMode.MANUAL)
        await orchestrator.run(request, "run-human-missing-source")
        edited_args = {
            "descriptor": interface_descriptor(
                program='root = Col([Text("查询")])',
                source_tool_call_ids=["call-missing"],
            )
        }
        interrupt = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]
        await orchestrator.resume(
            RuntimeResumeRequest(
                session_id=request.session_id,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                interrupt_id=interrupt["interrupt_id"],
                idempotency_key="idem-missing-src",
                response=InterruptResponse(
                    action=InterruptAction.EDIT,
                    edits={"call-iface": edited_args},
                ),
                request_id="req-resume-missing-src",
            ),
            "run-human-missing-source-resume",
        )

        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        denied_records = [
            r
            for r in await archive.list_records(request.session_id)
            if r.kind == "tool.result" and r.payload.get("status") == "denied"
        ]
        assert denied_records
        decision = denied_records[-1].payload["decision"]
        assert decision["decision"] == "deny"
        assert decision["presentation"]["code"] == "SOURCE_RECORD_MISSING"
        assert decision["presentation"]["source_tool_call_ids"] == ["call-missing"]
        assert decision["presentation"]["rule_tier"] == "hard_deny"
        assert decision["presentation"]["rules_version"]

    async def test_manual_edit_passing_recheck_records_source_ids_and_rules_version(self) -> None:
        classifier = RecordingClassifier(
            PresentationOutcome(
                decision=PresentationDecision.ALLOW,
                reason="原界面符合要求",
                rule="presentation_classifier",
                source="classifier",
                classifier="presentation-model-x",
                rule_tier="allow",
            )
        )
        args = {"descriptor": interface_descriptor(program='root = Col([Text("原界面")])')}
        _g, events, orchestrator, archive = self.harness_setup(
            args, classifier=classifier
        )
        harness = PresentationGraphHarness()
        request = harness.make_request(review_mode=ReviewMode.MANUAL)
        await orchestrator.run(request, "run-human-edit-pass")
        assert len(classifier.calls) == 1

        edited_args = {
            "descriptor": interface_descriptor(program='root = Col([Text("人工修订后")])')
        }
        await self.resume(
            request,
            orchestrator,
            events,
            InterruptResponse(
                action=InterruptAction.EDIT, edits={"call-iface": edited_args}
            ),
            "edit-pass",
        )

        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        presentation = generated[0]
        assert presentation["decision"] == "allow"
        assert presentation["source_tool_call_ids"] == ["call-1"]
        assert presentation["rule_tier"] == "allow"
        assert presentation["rules_version"]
        assert presentation["rules_source"]
        assert presentation["source"] == "rules"
        assert presentation["classifier"] is None
        assert len(classifier.calls) == 1
        intents = [
            r
            for r in await archive.list_records(request.session_id)
            if r.kind == "tool.call" and r.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        review = intents[-1].payload["review"]
        assert "presentation" in review
        assert "presentation_audit" not in review
        PresentationRecord.model_validate(review["presentation"])

    async def test_manual_confirm_keeps_prior_classifier_audit_without_duplicate_field(
        self,
    ) -> None:
        classifier = RecordingClassifier(
            PresentationOutcome(
                decision=PresentationDecision.ALLOW,
                reason="数值与来源一致",
                rule="presentation_classifier",
                source="classifier",
                classifier="presentation-model-x",
                rule_tier="allow",
            )
        )
        args = {"descriptor": interface_descriptor(program='root = Col([Text("原界面")])')}
        _g, events, orchestrator, archive = self.harness_setup(
            args, classifier=classifier
        )
        harness = PresentationGraphHarness()
        request = harness.make_request(review_mode=ReviewMode.MANUAL)
        await orchestrator.run(request, "run-human-confirm-pass")
        await self.resume(
            request,
            orchestrator,
            events,
            InterruptResponse(action=InterruptAction.CONFIRM),
            "confirm-pass",
        )

        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        presentation = generated[0]
        assert presentation["source"] == "classifier"
        assert presentation["classifier"] == "presentation-model-x"
        assert presentation["source_tool_call_ids"] == ["call-1"]
        assert presentation["rule_tier"] == "allow"
        assert presentation["rules_version"]
        intents = [
            r
            for r in await archive.list_records(request.session_id)
            if r.kind == "tool.call" and r.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        review = intents[-1].payload["review"]
        assert "presentation" in review
        assert "presentation_audit" not in review

    async def test_retry_limit_outcome_has_complete_audit_metadata(self) -> None:
        harness = PresentationGraphHarness()
        classifier = RecordingClassifier(
            PresentationOutcome(
                decision=PresentationDecision.DENY,
                reason="界面数据与来源不一致，请核对后重试",
                rule="presentation_classifier",
                rule_tier="hard_deny",
            )
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=StaticSourceToolResultReader()
        )
        batch = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": INTERFACE_TOOL_NAME,
                    "args": {"descriptor": interface_descriptor()},
                    "id": f"call-retry-{i}",
                }
                for i in range(4)
            ],
        )
        model = ScriptedToolModel(turns=[batch, AIMessage(content="改用文字说明")])
        _g, _events, orchestrator, archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-retry-audit")

        denied_results = [
            r
            for r in await archive.list_records(request.session_id)
            if r.kind == "tool.result" and r.payload.get("status") == "denied"
        ]
        assert len(denied_results) == 4
        limited = denied_results[-1].payload["decision"]["presentation"]
        assert limited["code"] == "PRESENTATION_RETRY_LIMIT"
        assert limited["rule_tier"] == "hard_deny"
        assert limited["rules_version"]
        assert limited["rules_source"]
        assert limited["source"] == "rules"
        assert limited["classifier"] is None
        assert limited["source_tool_call_ids"] == ["call-1"]
        PresentationRecord.model_validate(limited)

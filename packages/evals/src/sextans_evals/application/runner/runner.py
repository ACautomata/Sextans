from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any, Protocol
from uuid import UUID, uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime_app.archive import InMemoryArchiveRecorder
from runtime_app.gate.idempotency import InMemoryIdempotencyStore
from runtime_app.graph import ReActGraph
from runtime_app.handoff.draft import HandoffDraftGraph, HandoffDraftRunner
from runtime_app.review.classifier import LlmReviewClassifier
from runtime_app.review.policy import ReviewPolicy
from runtime_app.review.rules import DeterministicReviewRules
from runtime_app.runner import RunOrchestrator
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.registry import SkillRegistry
from sextans_contracts import (
    InterruptAction,
    InterruptResponse,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)

from sextans_evals.application.dataset.model import EvalCase
from sextans_evals.application.runner.model import (
    CaseTrace,
    CitationTrace,
    ToolCallTrace,
)

MAX_AUTO_CONFIRMS = 5
CITATION_PATTERNS = (
    re.compile(r"10\.\d{4,9}/[^\s，。；;、,()（）\[\]\"'<>]+"),
    re.compile(r"\bCN\d{6,}[A-Z]?\b"),
    re.compile(r"\bSOP-[A-Z]+-\d+\b"),
    re.compile(r"\bP-\d{3}\b"),
)


class ToolProvider(Protocol):
    def tools(self) -> dict[str, Any]: ...


class RecordingEventWriter:
    """In-memory event sink that records runtime SSE events for trace extraction."""

    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id: UUID, event_type: SSEEventType, data: dict[str, Any]) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind is event_type]


class CitationExtractor:
    """Extracts citation identifiers from answers, artifact payloads and handoff drafts."""

    def from_answer(self, text: str) -> list[CitationTrace]:
        found: list[CitationTrace] = []
        for pattern in CITATION_PATTERNS:
            for match in pattern.findall(text):
                identifier = match.rstrip(".,;:")
                found.append(CitationTrace(identifier=identifier, source="answer"))
        return found

    def from_payload(self, payload: Any, source: str) -> list[CitationTrace]:
        found: list[CitationTrace] = []
        self._collect(payload, source, found)
        return found

    def _collect(self, value: Any, source: str, found: list[CitationTrace]) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "evidence_refs" and isinstance(item, list):
                    for ref in item:
                        if isinstance(ref, str) and ref.strip():
                            found.append(CitationTrace(identifier=ref.strip(), source=source))
                else:
                    self._collect(item, source, found)
        elif isinstance(value, list):
            for item in value:
                self._collect(item, source, found)


class TraceBuilder:
    """Builds a CaseTrace from the final graph state and recorded runtime events."""

    def __init__(self, extractor: CitationExtractor | None = None) -> None:
        self._extractor = extractor or CitationExtractor()

    def build(
        self,
        case: EvalCase,
        messages: Sequence[Any],
        events: RecordingEventWriter,
        handoff: dict[str, Any] | None,
        handoff_error: str | None,
    ) -> CaseTrace:
        decisions = self._decisions(events)
        tool_messages = {
            message.tool_call_id: message
            for message in messages
            if isinstance(message, ToolMessage)
        }
        tool_calls: list[ToolCallTrace] = []
        final_answer = ""
        for message in messages:
            if not isinstance(message, AIMessage):
                continue
            if not message.tool_calls:
                final_answer = self._text_of(message.content)
                continue
            for call in message.tool_calls:
                call_id = str(call.get("id") or "")
                tool_message = tool_messages.get(call_id)
                payload = self._parse_payload(tool_message)
                tool_calls.append(
                    ToolCallTrace(
                        tool_name=str(call["name"]),
                        args=dict(call.get("args") or {}),
                        review_decision=decisions.get(call_id),
                        status=self._status(payload),
                        output=payload,
                    )
                )
        artifacts = events.of_type(SSEEventType.ARTIFACT_CREATED)
        available = self._available_identifiers(tool_calls)
        cited = self._cited(final_answer, artifacts, handoff)
        return CaseTrace(
            case=case,
            tool_calls=tuple(tool_calls),
            final_answer=final_answer,
            artifacts=tuple(artifacts),
            artifact_ids=tuple(
                str(item.get("artifact_id"))
                for item in artifacts
                if item.get("validation_state") != "failed"
                and item.get("validation_state") != "indeterminate"
            ),
            available_identifiers=frozenset(available),
            cited_identifiers=tuple(cited),
            handoff=handoff,
            handoff_error=handoff_error,
            run_error=None,
        )

    def _decisions(self, events: RecordingEventWriter) -> dict[str, str]:
        decisions: dict[str, str] = {}
        for data in events.of_type(SSEEventType.REVIEW_DECIDED):
            decisions[str(data.get("tool_call_id"))] = str(data.get("decision"))
        for data in events.of_type(SSEEventType.INTERRUPT_RESOLVED):
            for item in data.get("decisions", []):
                decisions[str(item.get("tool_call_id"))] = str(item.get("decision"))
        return decisions

    def _parse_payload(self, message: ToolMessage | None) -> dict[str, Any] | None:
        if message is None:
            return None
        text = self._text_of(message.content)
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return {"ok": True, "content": text}
        return parsed if isinstance(parsed, dict) else {"ok": True, "content": parsed}

    def _status(self, payload: dict[str, Any] | None) -> str | None:
        if payload is None:
            return None
        if payload.get("decision") == "deny":
            return "denied"
        return "error" if payload.get("ok") is False else "success"

    def _available_identifiers(self, tool_calls: Sequence[ToolCallTrace]) -> set[str]:
        available: set[str] = set()
        for call in tool_calls:
            output = call.output or {}
            if call.tool_name == "search_knowledge":
                for passage in output.get("passages", []) or []:
                    if isinstance(passage, dict):
                        self._add_identifier(available, passage.get("identifier"))
                        self._add_identifier(available, passage.get("passage_id"))
            elif call.tool_name == "fetch_passage":
                passage = output.get("passage")
                if isinstance(passage, dict):
                    self._add_identifier(available, passage.get("identifier"))
                    self._add_identifier(available, passage.get("passage_id"))
        return available

    def _add_identifier(self, available: set[str], value: Any) -> None:
        if isinstance(value, str) and value.strip():
            available.add(value.strip())

    def _cited(
        self,
        final_answer: str,
        artifacts: Sequence[dict[str, Any]],
        handoff: dict[str, Any] | None,
    ) -> list[CitationTrace]:
        cited = self._extractor.from_answer(final_answer)
        for artifact in artifacts:
            cited.extend(self._extractor.from_payload(artifact.get("payload"), "artifact"))
        if isinstance(handoff, dict):
            cited.extend(self._extractor.from_payload(handoff.get("payload"), "handoff"))
        seen: set[tuple[str, str]] = set()
        unique: list[CitationTrace] = []
        for item in cited:
            key = (item.identifier, item.source)
            if key not in seen:
                seen.add(key)
                unique.append(item)
        return unique

    @staticmethod
    def _text_of(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        return str(content)


class EvalRunner:
    """Runs one evaluation case through the real ReAct graph, review policy and handoff node."""

    def __init__(
        self,
        main_model: BaseChatModel,
        review_model: BaseChatModel,
        tool_provider: ToolProvider,
        skills: SkillRegistry | None = None,
        catalog: ToolCatalog | None = None,
        trace_builder: TraceBuilder | None = None,
    ) -> None:
        self._main_model = main_model
        self._review_model = review_model
        self._tool_provider = tool_provider
        self._skills = skills or SkillRegistry.default()
        self._catalog = catalog or ToolCatalog.default()
        self._trace_builder = trace_builder or TraceBuilder()

    async def run_case(self, case: EvalCase) -> CaseTrace:
        events = RecordingEventWriter()
        rules = DeterministicReviewRules.default(self._skills, self._catalog)
        policy = ReviewPolicy(rules, LlmReviewClassifier(self._review_model))
        archive = InMemoryArchiveRecorder()
        graph = ReActGraph(
            self._main_model,
            tools=self._tool_provider.tools(),
            checkpointer=InMemorySaver(),
            policy=policy,
            skills=self._skills,
            catalog=self._catalog,
            events=events,
            archive=archive,
        ).compile()
        orchestrator = RunOrchestrator(
            graph,
            events,
            idempotency=InMemoryIdempotencyStore(),
            skills=self._skills,
            archive=archive,
        )
        session_id = uuid4()
        tenant_id = uuid4()
        user_id = uuid4()
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            stage=case.stage,
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": case.task}]
            ),
            request_id=f"eval-{case.case_id}",
            active_skills=list(case.active_skills),
        )
        await orchestrator.run(request, f"run-{case.case_id}-1")
        await self._auto_confirm(orchestrator, events, request)
        config = {"configurable": {"thread_id": str(session_id)}}
        snapshot = await graph.aget_state(config)
        messages = list(snapshot.values.get("messages") or [])
        handoff, handoff_error = await self._draft_handoff(graph, case, session_id)
        return self._trace_builder.build(case, messages, events, handoff, handoff_error)

    async def _auto_confirm(
        self,
        orchestrator: RunOrchestrator,
        events: RecordingEventWriter,
        request: RuntimeRunRequest,
    ) -> None:
        for attempt in range(MAX_AUTO_CONFIRMS):
            requested = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
            resolved = events.of_type(SSEEventType.INTERRUPT_RESOLVED)
            if len(requested) <= len(resolved):
                return
            interrupt_id = str(requested[-1].get("interrupt_id") or "")
            resume = RuntimeResumeRequest(
                session_id=request.session_id,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                interrupt_id=interrupt_id,
                idempotency_key=f"eval-resume-{request.request_id}-{attempt}",
                response=InterruptResponse(action=InterruptAction.CONFIRM),
                request_id=f"eval-resume-{attempt}",
            )
            await orchestrator.resume(resume, f"run-{request.request_id}-resume-{attempt}")

    async def _draft_handoff(
        self, graph: Any, case: EvalCase, session_id: UUID
    ) -> tuple[dict[str, Any] | None, str | None]:
        if case.expected_handoff is None:
            return None, None
        runner = HandoffDraftRunner(
            graph, HandoffDraftGraph(self._review_model).compile(), self._skills
        )
        instruction = case.handoff_instruction or "请将本阶段结论整理为交接文档。"
        try:
            draft = await runner.draft(session_id, instruction)
        except Exception as exc:  # noqa: BLE001 - recorded as a failed handoff check
            return None, str(exc)
        return draft.model_dump(mode="json"), None

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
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
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import (
    ArchiveActor,
    ArchiveDraft,
    ArchiveRecord,
    ArchiveUnavailable,
)
from runtime.app.compaction.model import (
    CompactionConfig,
    CompactionScope,
    ContextProjection,
    ProjectionBuildInput,
    ProjectionSlot,
)
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.compaction.validation import ProjectionValidator
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType


class SafetyEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class SafetyScriptedModel(BaseChatModel):
    turns: list[AIMessage] = Field(default_factory=list)
    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "compaction-safety-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _next_message(self) -> AIMessage:
        if self.turns:
            return self.turns.pop(0)
        return AIMessage(content=f"回答{len(self.seen)}", id=f"ai-safety-{len(self.seen)}")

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


class FaultArchiveRecorder:
    """ArchiveRecorder adapter with programmable failures per record kind."""

    def __init__(self) -> None:
        self.inner = InMemoryArchiveRecorder()
        self.fail_kinds: set[str] = set()
        self.fail_all = False
        self.failures_by_kind: dict[str, int] = {}

    async def append(self, draft: ArchiveDraft):
        if self.fail_all or draft.kind in self.fail_kinds:
            self.failures_by_kind[draft.kind] = self.failures_by_kind.get(draft.kind, 0) + 1
            raise ConnectionError(f"injected archive failure for {draft.kind}")
        return await self.inner.append(draft)

    async def list_records(self, session_id: UUID) -> list[ArchiveRecord]:
        return await self.inner.list_records(session_id)


class FaultProjectionRepository:
    """ProjectionRepository adapter with fault injection and read corruption hooks."""

    def __init__(self, inner: InMemoryProjectionRepository | None = None) -> None:
        self.inner = inner or InMemoryProjectionRepository()
        self.save_candidate_calls = 0
        self.fail_methods: set[str] = set()
        self.corrupt_projection: Callable[[ContextProjection], ContextProjection] | None = None
        self.corrupt_active: Callable[[ContextProjection], ContextProjection] | None = None
        self.corrupt_slots: (
            Callable[[tuple[ProjectionSlot, ...]], tuple[ProjectionSlot, ...]] | None
        ) = None

    def _check(self, method: str) -> None:
        if method in self.fail_methods:
            raise ConnectionError(f"injected repository failure in {method}")

    async def save_candidate(self, projection, slots):
        self.save_candidate_calls += 1
        self._check("save_candidate")
        return await self.inner.save_candidate(projection, slots)

    async def get_projection(self, projection_id):
        self._check("get_projection")
        row = await self.inner.get_projection(projection_id)
        if row is not None and self.corrupt_projection is not None:
            return self.corrupt_projection(row)
        return row

    async def get_active(self, thread_id: str):
        self._check("get_active")
        row = await self.inner.get_active(thread_id)
        if row is not None and self.corrupt_active is not None:
            return self.corrupt_active(row)
        return row

    async def activate(self, thread_id: str, projection_id) -> None:
        self._check("activate")
        await self.inner.activate(thread_id, projection_id)

    async def list_projections(self, thread_id: str):
        self._check("list_projections")
        return await self.inner.list_projections(thread_id)

    async def slots_for(self, projection_id):
        self._check("slots_for")
        slots = await self.inner.slots_for(projection_id)
        if self.corrupt_slots is not None:
            return self.corrupt_slots(slots)
        return slots

    async def load_circuit(self, thread_id: str):
        self._check("load_circuit")
        return await self.inner.load_circuit(thread_id)

    async def save_circuit(self, circuit) -> None:
        self._check("save_circuit")
        await self.inner.save_circuit(circuit)


class SafetyHarness:
    def __init__(
        self,
        *,
        max_tokens: int = 3000,
        repo: FaultProjectionRepository | None = None,
        archive: FaultArchiveRecorder | None = None,
        failure_threshold: int = 3,
        sequence_lookup=None,
    ) -> None:
        self.archive = archive or FaultArchiveRecorder()
        self.repo = repo or FaultProjectionRepository()
        self.budget = ContextBudget(max_tokens=max_tokens, tool_output_max_chars=12000)
        self.failure_threshold = failure_threshold
        self.model = SafetyScriptedModel()
        self.events = SafetyEventWriter()
        graph = ReActGraph(
            self.model,
            tools={},
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=self.budget,
            archive=self.archive,
            events=self.events,
            compaction_config=CompactionConfig(
                trigger_fraction=0.70,
                tail_fraction=0.20,
                failure_threshold=failure_threshold,
            ),
            projection_repository=self.repo,
            archive_sequence_lookup=sequence_lookup,
        )
        self.graph = graph.compile()
        self.orchestrator = RunOrchestrator(self.graph, self.events, archive=self.archive)

    def make_compactor(self, *, content_reader=None, sequence_lookup=None) -> ContextCompactor:
        return ContextCompactor(
            config=CompactionConfig(
                trigger_fraction=0.70,
                tail_fraction=0.20,
                failure_threshold=self.failure_threshold,
            ),
            repository=self.repo,
            sequence_lookup=sequence_lookup or RecorderArchiveSequenceLookup(self.archive),
            trajectory=ArchiveCapture(self.archive, max_retries=0),
            context_budget=self.budget,
            content_reader=content_reader,
        )

    @staticmethod
    def history(
        prefix_chars: int = 40, count: int = 10, filler_chars: int = 140
    ) -> list[BaseMessage]:
        messages: list[BaseMessage] = [
            HumanMessage(
                content="初始约束：只用去离子水，温度不超过 50 度。" + "头" * prefix_chars,
                id="safety-msg-0",
            )
        ]
        for index in range(1, count):
            messages.append(
                HumanMessage(
                    content=f"约束第{index}条：浓度记录" + f"水{index}" * filler_chars,
                    id=f"safety-msg-{index}",
                )
            )
        messages.append(HumanMessage(content="最新指令：保持恒温。", id="safety-msg-last"))
        return messages

    async def seed(
        self,
        session_id: UUID,
        messages: list[BaseMessage],
        thread_id: str | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> dict[str, Any]:
        resolved_thread = thread_id or str(session_id)
        config = {"configurable": {"thread_id": resolved_thread}}
        base = {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "active_skills": [],
            "available_skills": [],
            "run_id": "run-seed",
            "request_id": "req-seed",
            "actor_kind": actor_kind,
            "actor_id": actor_id,
        }
        await self.graph.aupdate_state(config, base, as_node="__start__")
        return config

    async def run_turn(
        self,
        session_id: UUID,
        text: str,
        run_id: str,
        thread_id: str | None = None,
    ) -> None:
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": text}]),
            request_id=f"req-{run_id}",
            role="member",
            execution_id=thread_id,
        )
        await self.orchestrator.run(request, run_id)

    def prompt_tokens(self, prompt: list[BaseMessage]) -> int:
        total = 0
        for message in prompt:
            total += self.budget.estimate_message(message)
        return total

    @staticmethod
    def compacted(records: list[ArchiveRecord]) -> list[ArchiveRecord]:
        return [r for r in records if r.kind == "context.compacted"]

    @staticmethod
    def failed(records: list[ArchiveRecord]) -> list[ArchiveRecord]:
        return [r for r in records if r.kind == "context.compaction.failed"]

    def assert_completed_without_archive_failure(self) -> None:
        statuses = [
            data.get("status")
            for _, event_type, data in self.events.events
            if event_type == SSEEventType.MESSAGE_COMPLETED
        ]
        assert "archive_failed" not in statuses
        assert "completed" in statuses


class TestProjectionSwitchSafety:
    async def test_persist_failure_without_previous_falls_back_to_bounded_trim_and_audits(
        self,
    ) -> None:
        repo = FaultProjectionRepository()
        repo.fail_methods.add("save_candidate")
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        history = harness.history(count=12, filler_chars=180)
        await harness.seed(session_id, history)

        await harness.run_turn(session_id, "现在执行下一步。", "run-persist-fail-1")

        harness.assert_completed_without_archive_failure()
        assert len(harness.model.seen) == 1
        sent = harness.model.seen[0]
        assert sent, "fallback context must never be empty"
        assert not [m for m in sent if m.additional_kwargs.get("derived_context")]
        assert any("现在执行下一步。" in str(m.content) for m in sent)
        assert harness.prompt_tokens(sent) <= harness.budget.input_budget_tokens

        records = await harness.archive.list_records(session_id)
        assert harness.compacted(records) == []
        failures = harness.failed(records)
        assert len(failures) == 1
        payload = failures[0].payload
        assert payload["reason_code"] == "projection_persist_failed"
        assert payload["fallback_view"] == "deterministic_trim"
        assert payload["circuit_open"] is False
        assert any(r.kind == "context.trimmed" for r in records)
        assert await repo.get_active(str(session_id)) is None

        snapshot = await harness.graph.aget_state({"configurable": {"thread_id": str(session_id)}})
        checkpoint_contents = [str(m.content) for m in snapshot.values["messages"]]
        for original in history:
            assert str(original.content) in checkpoint_contents

    async def test_persist_failure_with_previous_keeps_previous_projection_view(self) -> None:
        inner_repo = InMemoryProjectionRepository()
        repo = FaultProjectionRepository(inner_repo)
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))

        await harness.run_turn(session_id, "第一轮问题。", "run-first")
        active_first = await inner_repo.get_active(thread_id)
        assert active_first is not None
        sent_first = harness.model.seen[0]
        assert any(m.additional_kwargs.get("derived_context") for m in sent_first)
        # Ensure next turn triggers compaction again and fails persistence.
        repo.fail_methods.add("save_candidate")

        await harness.run_turn(session_id, "第二轮新指令：补充约束丙。", "run-second")

        harness.assert_completed_without_archive_failure()
        assert len(harness.model.seen) == 2
        sent_second = harness.model.seen[1]
        derived = [m for m in sent_second if m.additional_kwargs.get("derived_context")]
        assert len(derived) == 1
        assert derived[0].additional_kwargs["projection_id"] == str(active_first.projection_id)
        assert harness.prompt_tokens(sent_second) <= harness.budget.input_budget_tokens
        assert (await inner_repo.get_active(thread_id)).projection_id == (
            active_first.projection_id
        )

        records = await harness.archive.list_records(session_id)
        assert len(harness.compacted(records)) == 1
        failures = harness.failed(records)
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_persist_failed"
        assert failures[0].payload["fallback_view"] == "previous_projection"
        assert failures[0].payload["circuit_open"] is False

    async def test_tampered_hash_or_content_blocks_candidate_visibility(self) -> None:
        for mode in ("hash", "text"):
            repo = FaultProjectionRepository()
            harness = SafetyHarness(max_tokens=3000, repo=repo)
            session_id = uuid4()
            await harness.seed(session_id, harness.history(count=12, filler_chars=180))

            def corrupt(p: ContextProjection, mode: str = mode) -> ContextProjection:
                if mode == "hash":
                    return replace(p, content_hash="f" * 64)
                return replace(p, content_text=p.content_text + "\n被篡改的附加内容")

            repo.corrupt_projection = corrupt
            await harness.run_turn(session_id, "触发压缩。", f"run-tamper-{mode}")

            harness.assert_completed_without_archive_failure()
            sent = harness.model.seen[0]
            assert harness.prompt_tokens(sent) <= harness.budget.input_budget_tokens
            assert not [m for m in sent if m.additional_kwargs.get("derived_context")]
            assert await repo.get_active(str(session_id)) is None
            records = await harness.archive.list_records(session_id)
            assert harness.compacted(records) == []
            failures = harness.failed(records)
            assert len(failures) == 1
            assert failures[0].payload["reason_code"] == "projection_validation_failed"
            assert failures[0].payload["fallback_view"] == "deterministic_trim"
            assert failures[0].payload["circuit_open"] is False

    async def test_missing_archive_reference_blocks_candidate_visibility(self) -> None:
        repo = FaultProjectionRepository()
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        phantom_id = uuid4()

        repo.corrupt_projection = lambda p: replace(
            p, replaced_record_ids=(*p.replaced_record_ids, phantom_id)
        )
        await harness.run_turn(session_id, "触发压缩。", "run-missing-ref")

        harness.assert_completed_without_archive_failure()
        sent = harness.model.seen[0]
        assert harness.prompt_tokens(sent) <= harness.budget.input_budget_tokens
        assert not [m for m in sent if m.additional_kwargs.get("derived_context")]
        records = await harness.archive.list_records(session_id)
        assert phantom_id not in {r.id for r in records}
        assert harness.compacted(records) == []
        failures = harness.failed(records)
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_validation_failed"
        assert failures[0].payload["fallback_view"] == "deterministic_trim"

    async def test_watermark_mismatch_or_non_monotonic_blocks_new_activation(self) -> None:
        for mode in ("tail_orphan", "to_seq_corrupt"):
            repo = FaultProjectionRepository()
            harness = SafetyHarness(max_tokens=3000, repo=repo)
            session_id = uuid4()
            thread_id = str(session_id)
            await harness.seed(session_id, harness.history(count=12, filler_chars=180))
            await harness.run_turn(session_id, "第一轮。", f"run-wm-base-{mode}")
            active_first = await repo.get_active(thread_id)
            assert active_first is not None

            def corrupt(p: ContextProjection, mode: str = mode) -> ContextProjection:
                if mode == "tail_orphan":
                    return replace(p, tail_start_message_id="missing-tail-message")
                return replace(p, to_seq=p.to_seq + 5000)

            repo.corrupt_projection = corrupt
            await harness.run_turn(session_id, "第二轮补充新内容" + "补" * 200, f"run-wm-{mode}")

            harness.assert_completed_without_archive_failure()
            sent_second = harness.model.seen[1]
            derived = [m for m in sent_second if m.additional_kwargs.get("derived_context")]
            if mode == "tail_orphan":
                assert derived
            active_after = await repo.get_active(thread_id)
            assert active_after is not None
            assert active_after.projection_id == active_first.projection_id
            assert len(derived) == 1
            assert derived[0].additional_kwargs["projection_id"] == str(active_first.projection_id)
            records = await harness.archive.list_records(session_id)
            assert len(harness.compacted(records)) == 1
            failures = harness.failed(records)
            assert len(failures) == 1
            assert failures[0].payload["reason_code"] == "projection_validation_failed"

    async def test_oversized_persisted_projection_exceeding_token_cap_is_not_visible(
        self,
    ) -> None:
        repo = FaultProjectionRepository()
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))

        repo.corrupt_projection = lambda p: replace(
            p,
            content_text="撑" * 30000,
            tokens_after=30000,
        )
        await harness.run_turn(session_id, "触发压缩。", "run-token-overflow")

        harness.assert_completed_without_archive_failure()
        sent = harness.model.seen[0]
        assert sent
        assert harness.prompt_tokens(sent) <= harness.budget.input_budget_tokens
        for message in sent:
            assert "撑" * 100 not in str(message.content)
        records = await harness.archive.list_records(session_id)
        assert harness.compacted(records) == []
        failures = harness.failed(records)
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_validation_failed"
        assert failures[0].payload["fallback_view"] == "deterministic_trim"


class TestCompactionArchiveAndFailClosedBoundaries:
    async def test_compacted_archive_failure_falls_back_without_activating_candidate(
        self,
    ) -> None:
        harness = SafetyHarness(max_tokens=3000)
        harness.archive.fail_kinds.add("context.compacted")
        session_id = uuid4()
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))

        await harness.run_turn(session_id, "归档失败时的降级指令。", "run-cmp-arch-fail")

        harness.assert_completed_without_archive_failure()
        assert len(harness.model.seen) == 1
        sent = harness.model.seen[0]
        assert sent
        assert not [m for m in sent if m.additional_kwargs.get("derived_context")]
        assert await harness.repo.get_active(str(session_id)) is None
        candidates = await harness.repo.list_projections(str(session_id))
        assert len(candidates) == 1  # candidate row persisted but never activated

        records = await harness.archive.list_records(session_id)
        assert harness.compacted(records) == []
        failures = harness.failed(records)
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "compacted_archive_failed"
        assert failures[0].payload["fallback_view"] == "deterministic_trim"
        assert failures[0].payload["circuit_open"] is False

    async def test_compacted_archive_failure_with_previous_keeps_previous_view(
        self,
    ) -> None:
        harness = SafetyHarness(max_tokens=3000)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        await harness.run_turn(session_id, "第一轮。", "run-cmp-first")
        active_first = await harness.repo.get_active(thread_id)
        assert active_first is not None

        harness.archive.fail_kinds.add("context.compacted")
        await harness.run_turn(
            session_id,
            "第二轮长输入补充约束：" + "新" * 1200,
            "run-cmp-arch-fail-2",
        )

        harness.assert_completed_without_archive_failure()
        assert len(harness.model.seen) == 2
        sent_second = harness.model.seen[1]
        derived = [m for m in sent_second if m.additional_kwargs.get("derived_context")]
        assert len(derived) == 1
        assert derived[0].additional_kwargs["projection_id"] == str(active_first.projection_id)
        active_after = await harness.repo.get_active(thread_id)
        assert active_after is not None
        assert active_after.projection_id == active_first.projection_id
        records = await harness.archive.list_records(session_id)
        assert len(harness.compacted(records)) == 1
        failures = harness.failed(records)
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "compacted_archive_failed"
        assert failures[0].payload["fallback_view"] == "previous_projection"

    async def test_failed_audit_write_failure_keeps_local_fallback_and_model_records(
        self,
    ) -> None:
        harness = SafetyHarness(max_tokens=3000)
        harness.archive.fail_kinds.update({"context.compacted", "context.compaction.failed"})
        session_id = uuid4()
        history = harness.history(count=12, filler_chars=180)
        await harness.seed(session_id, history)

        await harness.run_turn(session_id, "失败审计也不可写。", "run-audit-unwritable")

        harness.assert_completed_without_archive_failure()
        assert len(harness.model.seen) == 1
        sent = harness.model.seen[0]
        assert sent
        assert harness.prompt_tokens(sent) <= harness.budget.input_budget_tokens
        assert not [m for m in sent if m.additional_kwargs.get("derived_context")]
        records = await harness.archive.list_records(session_id)
        assert harness.compacted(records) == []
        assert harness.failed(records) == []
        assert [r for r in records if r.kind == "model.request"]
        assert [r for r in records if r.kind == "model.response" and r.payload.get("message_id")]

        snapshot = await harness.graph.aget_state({"configurable": {"thread_id": str(session_id)}})
        checkpoint_contents = [str(m.content) for m in snapshot.values["messages"]]
        for original in history:
            assert str(original.content) in checkpoint_contents

    async def test_global_archive_outage_still_fails_closed_via_model_barrier(self) -> None:
        harness = SafetyHarness(max_tokens=3000)
        harness.archive.fail_all = True
        session_id = uuid4()
        state = {
            "messages": harness.history(count=12, filler_chars=180),
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "request_id": "req-outage",
            "run_id": "run-global-outage",
            "active_skills": [],
            "available_skills": [],
        }
        config = {"configurable": {"thread_id": str(session_id)}}

        with pytest.raises(ArchiveUnavailable):
            await harness.graph.ainvoke(state, config=config)

        assert harness.model.seen == []  # model.request barrier blocked invocation

    async def test_model_response_archive_failure_remains_fail_closed_after_fallback(
        self,
    ) -> None:
        harness = SafetyHarness(max_tokens=3000)
        harness.archive.fail_kinds.update({"context.compacted", "model.response"})
        session_id = uuid4()
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))

        await harness.run_turn(session_id, "响应归档故障。", "run-response-fail")

        assert len(harness.model.seen) == 1  # fallback prompt was still model-bound
        assert any(data.get("status") == "archive_failed" for _, _, data in harness.events.events)
        assert not any(
            data.get("status") == "completed"
            for _, event_type, data in harness.events.events
            if event_type == SSEEventType.MESSAGE_COMPLETED
        )


class TestCompactionCircuitBreaker:
    async def test_three_consecutive_failures_open_circuit_and_skip_until_reset(
        self,
    ) -> None:
        repo = FaultProjectionRepository()
        repo.fail_methods.add("save_candidate")
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        config = {"configurable": {"thread_id": thread_id}}

        for expected_count, expected_open in ((1, False), (2, False), (3, True)):
            await harness.graph.ainvoke({}, config=config)
            circuit = await repo.load_circuit(thread_id)
            assert circuit is not None
            assert circuit.consecutive_failures == expected_count
            assert circuit.circuit_open is expected_open

        records = await harness.archive.list_records(session_id)
        failures = harness.failed(records)
        assert [r.payload["circuit_open"] for r in failures] == [False, False, True]
        assert [r.payload["consecutive_failures"] for r in failures] == [1, 2, 3]
        candidates_after_open = await repo.list_projections(thread_id)
        sent_before_skip = len(harness.model.seen)

        # 4th call: circuit stays open with no new input -> skip auto compaction.
        await harness.graph.ainvoke({}, config=config)

        assert len(harness.model.seen) == sent_before_skip + 1  # model still called
        sent_skip = harness.model.seen[-1]
        assert sent_skip
        assert harness.prompt_tokens(sent_skip) <= harness.budget.input_budget_tokens + 1000
        records_after_skip = await harness.archive.list_records(session_id)
        assert len(harness.failed(records_after_skip)) == 3
        assert await repo.list_projections(thread_id) == candidates_after_open
        still_open = await repo.load_circuit(thread_id)
        assert still_open is not None and still_open.circuit_open is True
        assert still_open.consecutive_failures == 3

    async def test_circuit_state_survives_new_compactor_instance_and_manual_reset(
        self,
    ) -> None:
        repo = FaultProjectionRepository()
        repo.fail_methods.add("save_candidate")
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        config = {"configurable": {"thread_id": thread_id}}
        for _ in range(3):
            await harness.graph.ainvoke({}, config=config)

        # Fresh compactor instance over the same repository (restart simulation).
        fresh = harness.make_compactor()
        state_values = (await harness.graph.aget_state(config)).values
        before_count = len(await repo.list_projections(thread_id))
        view = await fresh.view_for(
            dict(state_values),
            "系统提示",
            [],
            thread_id=thread_id,
            trigger_source="auto",
        )
        assert view is None or all(
            not m.additional_kwargs.get("derived_context") for m in view.messages
        )
        assert len(await repo.list_projections(thread_id)) == before_count
        persisted = await repo.load_circuit(thread_id)
        assert persisted is not None and persisted.circuit_open is True

        # Manual reset persists and re-enables auto compaction.
        repo.fail_methods.discard("save_candidate")
        await fresh.reset_circuit(thread_id)
        reset_state = await repo.load_circuit(thread_id)
        assert reset_state is not None
        assert reset_state.circuit_open is False
        assert reset_state.consecutive_failures == 0

        await harness.graph.ainvoke({}, config=config)
        active = await repo.get_active(thread_id)
        assert active is not None
        closed = await repo.load_circuit(thread_id)
        assert closed is not None and not closed.circuit_open
        assert closed.consecutive_failures == 0

    async def test_canonical_watermark_advance_recovers_open_circuit(self) -> None:
        repo = FaultProjectionRepository()
        repo.fail_methods.add("save_candidate")
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        config = {"configurable": {"thread_id": thread_id}}
        for _ in range(3):
            await harness.graph.ainvoke({}, config=config)
        opened = await repo.load_circuit(thread_id)
        assert opened is not None and opened.circuit_open

        # Advance canonical user/tool history (new user message in checkpoint).
        repo.fail_methods.discard("save_candidate")
        await harness.graph.aupdate_state(
            config,
            {"messages": [HumanMessage(content="新用户约束：改用乙醇。", id="wm-advance-1")]},
        )
        await harness.graph.ainvoke({}, config=config)

        recovered = await repo.load_circuit(thread_id)
        assert recovered is not None
        assert not recovered.circuit_open
        assert recovered.consecutive_failures == 0
        active = await repo.get_active(thread_id)
        assert active is not None

    async def test_manual_compaction_can_attempt_and_reset_open_circuit(self) -> None:
        repo = FaultProjectionRepository()
        repo.fail_methods.add("save_candidate")
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        config = {"configurable": {"thread_id": thread_id}}
        for _ in range(3):
            await harness.graph.ainvoke({}, config=config)
        assert (await repo.load_circuit(thread_id)).circuit_open is True

        compactor = harness.make_compactor()
        # While circuit still open and persistence still failing, manual attempt fails
        # through failure path (increments consecutive_failures, circuit stays open).
        state_values = dict((await harness.graph.aget_state(config)).values)
        manual_failed = await compactor.view_for(
            state_values, "系统提示", [], thread_id=thread_id, trigger_source="manual"
        )
        assert manual_failed is None or all(
            not m.additional_kwargs.get("derived_context") for m in manual_failed.messages
        )
        still_open = await repo.load_circuit(thread_id)
        assert still_open is not None and still_open.circuit_open

        repo.fail_methods.discard("save_candidate")
        # Fresh compactor over same repo ensures decision comes from persisted state.
        compactor2 = harness.make_compactor()
        state_values2 = dict((await harness.graph.aget_state(config)).values)
        manual_ok = await compactor2.view_for(
            state_values2, "系统提示", [], thread_id=thread_id, trigger_source="manual"
        )
        assert manual_ok is not None and manual_ok.compacted_now is True
        reset = await repo.load_circuit(thread_id)
        assert reset is not None and not reset.circuit_open
        assert reset.consecutive_failures == 0
        compacted = harness.compacted(await harness.archive.list_records(session_id))
        assert compacted[-1].payload["trigger_source"] == "manual"

    async def test_circuit_is_isolated_by_thread_id_and_success_resets_count(self) -> None:
        repo = FaultProjectionRepository()
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_a = uuid4()
        session_b = uuid4()
        thread_a = str(session_a)
        thread_b = str(session_b)
        await harness.seed(
            session_a, harness.history(count=12, filler_chars=180), thread_id=thread_a
        )
        await harness.seed(
            session_b, harness.history(count=12, filler_chars=180), thread_id=thread_b
        )
        cfg_a = {"configurable": {"thread_id": thread_a}}
        cfg_b = {"configurable": {"thread_id": thread_b}}

        # Two failures on A, one on B interleaved -> independent consecutive counts.
        repo.fail_methods.add("save_candidate")
        await harness.graph.ainvoke({}, config=cfg_a)
        await harness.graph.ainvoke({}, config=cfg_a)
        await harness.graph.ainvoke({}, config=cfg_b)
        ca = await repo.load_circuit(thread_a)
        cb = await repo.load_circuit(thread_b)
        assert ca is not None and ca.consecutive_failures == 2 and not ca.circuit_open
        assert cb is not None and cb.consecutive_failures == 1 and not cb.circuit_open

        # Success on A resets its consecutive failure count.
        repo.fail_methods.discard("save_candidate")
        await harness.graph.ainvoke({}, config=cfg_a)
        ca_after = await repo.load_circuit(thread_a)
        assert ca_after is not None and ca_after.consecutive_failures == 0
        assert not ca_after.circuit_open

        # One new failure on A starts again at 1 with circuit closed.
        repo.fail_methods.add("save_candidate")
        # Force over-trigger even with active projection by appending a large user message.
        await harness.graph.aupdate_state(
            cfg_a,
            {"messages": [HumanMessage(content="新的大输入" + "大" * 1500, id="big-after-reset")]},
        )
        await harness.graph.ainvoke({}, config=cfg_a)
        ca_next = await repo.load_circuit(thread_a)
        assert ca_next is not None and ca_next.consecutive_failures == 1
        assert not ca_next.circuit_open


class TestCompactionFallbackBudgetBounds:
    async def test_previous_projection_fallback_bounds_huge_tail_and_keeps_pairs(
        self,
    ) -> None:
        harness = SafetyHarness(max_tokens=3000)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        await harness.run_turn(session_id, "首轮触发压缩。", "run-prev-base")
        active_first = await harness.repo.get_active(thread_id)
        assert active_first is not None

        # Append a large complete tool pair plus long user block so previous view overflows.
        big_tail = [
            AIMessage(
                content="",
                id="tail-big-ai",
                tool_calls=[{"name": "search", "args": {"q": "x"}, "id": "call-big-1"}],
            ),
            ToolMessage(
                content="工" * 6000,
                tool_call_id="call-big-1",
                id="tail-big-tool",
            ),
            HumanMessage(content="最新问题：" + "问" * 1500, id="tail-big-human"),
        ]
        await harness.graph.aupdate_state(
            {"configurable": {"thread_id": thread_id}},
            {"messages": big_tail},
        )
        harness.archive.fail_kinds.add("context.compacted")

        await harness.run_turn(session_id, "触发新一轮压缩但归档失败。", "run-prev-fallback")

        harness.assert_completed_without_archive_failure()
        sent = harness.model.seen[-1]
        derived = [m for m in sent if m.additional_kwargs.get("derived_context")]
        assert len(derived) == 1
        assert derived[0].additional_kwargs["projection_id"] == str(active_first.projection_id)
        assert sent.index(derived[0]) == 1  # immediately after system prompt
        body_tokens = sum(harness.budget.estimate_message(m) for m in sent[1:])
        assert 0 < body_tokens <= harness.budget.input_budget_tokens
        ai_calls = {c["id"] for m in sent if isinstance(m, AIMessage) for c in (m.tool_calls or [])}
        tool_ids = {m.tool_call_id for m in sent if isinstance(m, ToolMessage) and m.tool_call_id}
        assert tool_ids <= ai_calls
        assert any("触发新一轮压缩但归档失败" in str(m.content) for m in sent)

        records = await harness.archive.list_records(session_id)
        failures = harness.failed(records)
        assert len(failures) == 1
        assert failures[0].payload["fallback_view"] == "previous_projection"

    async def test_non_monotonic_watermark_regression_fails_validation(self) -> None:
        repo = FaultProjectionRepository()
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        await harness.run_turn(session_id, "首轮。", "run-mono-base")
        active_first = await repo.get_active(thread_id)
        assert active_first is not None

        repo.corrupt_active = lambda p: replace(p, to_seq=p.to_seq + 100000)
        await harness.run_turn(
            session_id,
            "新增讨论以超过触发线：" + "扩" * 1000,
            "run-mono-regress",
        )

        records = await harness.archive.list_records(session_id)
        failures = harness.failed(records)
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_validation_failed"
        assert failures[0].payload["detail"] == "watermark_invalid"
        assert len(harness.compacted(records)) == 1


class TestCompactionStorageFaultMatrix:
    @pytest.mark.parametrize(
        "method",
        ["save_candidate", "get_projection", "slots_for", "activate"],
    )
    async def test_repository_method_failures_fall_back_with_persist_reason(
        self, method: str
    ) -> None:
        repo = FaultProjectionRepository()
        repo.fail_methods.add(method)
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))

        await harness.run_turn(session_id, f"注入 {method} 故障。", f"run-matrix-{method}")

        harness.assert_completed_without_archive_failure()
        assert len(harness.model.seen) == 1
        sent = harness.model.seen[0]
        assert sent
        assert not [m for m in sent if m.additional_kwargs.get("derived_context")]
        assert await repo.get_active(str(session_id)) is None
        failures = harness.failed(await harness.archive.list_records(session_id))
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_persist_failed"
        assert failures[0].payload["fallback_view"] == "deterministic_trim"
        assert failures[0].payload["circuit_open"] is False

    async def test_circuit_still_breaks_in_memory_when_circuit_store_unavailable(self) -> None:
        repo = FaultProjectionRepository()
        repo.fail_methods.update({"save_circuit", "load_circuit", "save_candidate"})
        harness = SafetyHarness(max_tokens=3000, repo=repo)
        session_id = uuid4()
        thread_id = str(session_id)
        await harness.seed(session_id, harness.history(count=12, filler_chars=180))
        config = {"configurable": {"thread_id": thread_id}}

        for _ in range(3):
            await harness.graph.ainvoke({}, config=config)

        assert repo.save_candidate_calls == 3
        # 4th auto attempt is skipped via in-memory circuit cache even though
        # circuit state rows could not be persisted.
        await harness.graph.ainvoke({}, config=config)
        assert repo.save_candidate_calls == 3


class FixedSequenceLookup:
    """ArchiveSequenceLookup seam returning a fixed record id to sequence map."""

    def __init__(self, mapping: dict[UUID, int]) -> None:
        self.mapping = mapping

    async def sequences_for(
        self, session_id, record_ids, *, actor_kind, actor_id
    ) -> dict[UUID, int]:
        return {rid: self.mapping[rid] for rid in record_ids if rid in self.mapping}


class FaultContentReader:
    """CanonicalContentReader seam raising a programmed read exception."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def content_records(
        self,
        session_id: UUID,
        *,
        actor_kind: str,
        actor_id: str,
        record_ids,
        tool_call_ids,
        to_seq: int,
    ):
        self.calls += 1
        raise self.error


class SelectiveSequenceLookup:
    """Sequence lookup wrapper omitting selected record ids from results."""


class TestProjectionV2LedgerAndReaderSafety:
    def _ledger_history(self) -> list[BaseMessage]:
        messages: list[BaseMessage] = [
            HumanMessage(
                content="研发目标：制备高导热样品。硬性约束：固化温度不得超过 50 度。",
                id="v2-msg-0",
            )
        ]
        for index in range(1, 12):
            messages.append(
                HumanMessage(
                    content=(
                        f"约束第{index}条：浓度不得超过 {20 + index}%。"
                        f"测试记录显示批次 B-{index} 参数为 {index}.5 MPa。"
                    )
                    * 3,
                    id=f"v2-msg-{index}",
                )
            )
        messages.append(HumanMessage(content="最新指令：保持恒温。", id="v2-msg-last"))
        return messages

    @staticmethod
    def _corrupt_ledger_slot(
        slots: tuple[ProjectionSlot, ...],
    ) -> tuple[ProjectionSlot, ...]:
        return tuple(
            replace(slot, body=slot.body + "篡改台账")
            if slot.slot_key == "constraint_ledger"
            else slot
            for slot in slots
        )

    async def test_v2_ledger_and_evidence_slots_pass_validation_and_activate(self) -> None:
        harness = SafetyHarness(max_tokens=6000)
        session_id = uuid4()
        history = self._ledger_history()
        config = await harness.seed(session_id, history)
        state = await harness.graph.aget_state(config)
        compactor = harness.make_compactor()

        view = await compactor.view_for(dict(state.values), "系统提示", [], trigger_source="manual")

        assert view is not None and view.compacted_now
        assert view.projection.algorithm_version == "context-projection-v2"
        slots = await harness.repo.slots_for(view.projection.projection_id)
        slot_keys = {slot.slot_key for slot in slots}
        assert "constraint_ledger" in slot_keys
        assert "evidence" in slot_keys
        ledger = next(s for s in slots if s.slot_key == "constraint_ledger")
        assert ledger.body in view.projection.content_text
        assert view.projection.content_text in view.messages[0].content
        active = await harness.repo.get_active(str(session_id))
        assert active is not None and active.projection_id == view.projection.projection_id

    async def test_tampered_ledger_slot_fails_hash_and_keeps_previous_projection(self) -> None:
        harness = SafetyHarness(max_tokens=6000)
        session_id = uuid4()
        thread_id = str(session_id)
        history = self._ledger_history()
        config = await harness.seed(session_id, history)
        first = harness.make_compactor()
        state1 = await harness.graph.aget_state(config)
        view1 = await first.view_for(dict(state1.values), "系统提示", [], trigger_source="manual")
        assert view1 is not None and view1.compacted_now

        grown = dict(state1.values)
        grown["messages"] = [
            *grown["messages"],
            HumanMessage(content="追加约束：压力不得超过 8 MPa。", id="v2-extra-1"),
            HumanMessage(content="追加记录：实测温度为 42.5 °C。", id="v2-extra-2"),
        ]
        harness.repo.corrupt_slots = self._corrupt_ledger_slot
        second = harness.make_compactor()
        view2 = await second.view_for(grown, "系统提示", [], trigger_source="manual")

        assert view2 is not None and not view2.compacted_now
        assert view2.projection.projection_id == view1.projection.projection_id
        active = await harness.repo.get_active(thread_id)
        assert active is not None and active.projection_id == view1.projection.projection_id
        failures = harness.failed(await harness.archive.list_records(session_id))
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_validation_failed"
        assert failures[0].payload["detail"] == "hash_mismatch"
        assert failures[0].payload["fallback_view"] == "previous_projection"

    async def test_tampered_ledger_rendered_text_fails_content_check(self) -> None:
        harness = SafetyHarness(max_tokens=6000)
        session_id = uuid4()
        history = self._ledger_history()
        config = await harness.seed(session_id, history)
        view1 = await harness.make_compactor().view_for(
            dict((await harness.graph.aget_state(config)).values),
            "系统提示",
            [],
            trigger_source="manual",
        )
        assert view1 is not None and view1.compacted_now

        grown = dict((await harness.graph.aget_state(config)).values)
        grown["messages"] = [
            *grown["messages"],
            HumanMessage(content="追加约束：压力不得超过 8 MPa。", id="v2-extra-1"),
            HumanMessage(content="追加记录：实测温度为 42.5 °C。", id="v2-extra-2"),
        ]
        harness.repo.corrupt_projection = lambda p: replace(
            p,
            content_text=p.content_text.replace("## 约束台账", "## 伪造标题"),
        )
        view2 = await harness.make_compactor().view_for(
            grown,
            "系统提示",
            [],
            trigger_source="manual",
        )

        assert view2 is not None and not view2.compacted_now
        assert view2.projection.projection_id == view1.projection.projection_id
        failures = harness.failed(await harness.archive.list_records(session_id))
        assert len(failures) == 1
        assert failures[0].payload["detail"] == "content_mismatch"

    async def test_missing_provenance_reference_in_evidence_slot_fails_validation(self) -> None:
        budget = ContextBudget(max_tokens=8000, tool_output_max_chars=12000)
        session_id = uuid4()
        scope = CompactionScope(session_id, str(session_id), "main_assistant", "main")
        tool_message = ToolMessage(
            content="样品测试",
            tool_call_id="call-x",
            id="m-tool",
        )
        user_message = HumanMessage(content="硬性约束：温度不得超过 50 度。", id="m-human")
        tail_message = HumanMessage(content="最新指令", id="m-tail")
        messages = [user_message, tool_message, tail_message]
        rid_msg = uuid4()
        rid_tool = uuid4()
        rid_human = uuid4()
        actor = ArchiveActor(
            str(uuid4()),
            str(uuid4()),
            str(session_id),
            "run-x",
            kind="main_assistant",
            id="main",
        )

        def _record(rid: UUID, seq: int, kind: str, payload: dict[str, Any]) -> ArchiveRecord:
            return ArchiveRecord(
                id=rid,
                sequence=seq,
                actor=actor,
                kind=kind,
                payload=payload,
                payload_text=json.dumps(payload, ensure_ascii=False),
                sha256="a" * 64,
                integrity="verified",
                source="test",
                created_at=datetime.now(UTC),
            )

        records = [
            _record(
                rid_tool,
                3,
                "tool.result",
                {
                    "tool_call_id": "call-x",
                    "output": "检测报告：实测导热系数为 0.834 W/mK，收率 92.5%。",
                },
            ),
            _record(rid_msg, 4, "message.input", {"message": {"content": "样品测试"}}),
            _record(
                rid_human,
                5,
                "user.input",
                {"message": {"content": "硬性约束：温度不得超过 50 度。"}},
            ),
        ]
        seq_by_record = {r.id: r.sequence for r in records}
        build_input = ProjectionBuildInput(
            scope=scope,
            opening_message=user_message,
            opening_record_id=rid_human,
            opening_sequence=5,
            covered_messages=(user_message, tool_message),
            tail_message_ids=("m-tail",),
            tail_start_message_id="m-tail",
            tail_start_sequence=6,
            last_covered_message_id="m-tool",
            from_seq=4,
            to_seq=5,
            replaced_record_ids=(rid_msg, rid_human),
            seq_by_record=seq_by_record,
            archive_records=tuple(records),
            position_record_ids={0: rid_human, 1: rid_msg},
        )
        projection, slots = ProjectionBuilder(budget).build(build_input)
        assert projection.locate_tail(messages) == 2
        evidence_slot = next((s for s in slots if s.slot_key == "evidence"), None)
        assert evidence_slot is not None
        assert rid_tool in evidence_slot.record_ids

        healthy_lookup = FixedSequenceLookup(seq_by_record)
        validator = ProjectionValidator(budget, healthy_lookup)
        ok_result = await validator.validate(
            projection,
            slots,
            candidate=projection,
            messages=messages,
            tail_messages=[tail_message],
            system_prompt="系统提示",
            previous_active=None,
        )
        assert ok_result.ok

        partial_lookup = FixedSequenceLookup(
            {rid: seq for rid, seq in seq_by_record.items() if rid != rid_tool}
        )
        failing_result = await ProjectionValidator(budget, partial_lookup).validate(
            projection,
            slots,
            candidate=projection,
            messages=messages,
            tail_messages=[tail_message],
            system_prompt="系统提示",
            previous_active=None,
        )
        assert not failing_result.ok
        assert failing_result.code == "reference_missing"

    async def test_content_reader_archive_unavailable_falls_back_and_completes_turn(self) -> None:
        harness = SafetyHarness(max_tokens=4000)
        session_id = uuid4()
        config = await harness.seed(session_id, self._ledger_history())
        reader = FaultContentReader(ArchiveUnavailable("canonical content unavailable"))
        compactor = harness.make_compactor(content_reader=reader)

        view = await compactor.view_for(
            dict((await harness.graph.aget_state(config)).values),
            "系统提示",
            [],
            trigger_source="manual",
        )

        assert reader.calls == 1
        assert view is None
        assert await harness.repo.get_active(str(session_id)) is None
        failures = harness.failed(await harness.archive.list_records(session_id))
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_build_failed"
        assert failures[0].payload["fallback_view"] == "deterministic_trim"

    async def test_content_reader_failure_with_previous_uses_previous_projection(self) -> None:
        harness = SafetyHarness(max_tokens=6000)
        session_id = uuid4()
        thread_id = str(session_id)
        config = await harness.seed(session_id, self._ledger_history())
        state1 = dict((await harness.graph.aget_state(config)).values)
        view1 = await harness.make_compactor().view_for(
            state1, "系统提示", [], trigger_source="manual"
        )
        assert view1 is not None and view1.compacted_now

        grown = dict(state1)
        grown["messages"] = [
            *grown["messages"],
            HumanMessage(content="追加约束：压力不得超过 8 MPa。", id="v2-extra-1"),
            HumanMessage(content="追加记录：实测温度为 42.5 °C。", id="v2-extra-2"),
        ]
        reader = FaultContentReader(ArchiveUnavailable("object store read timeout"))
        view2 = await harness.make_compactor(content_reader=reader).view_for(
            grown, "系统提示", [], trigger_source="manual"
        )

        assert view2 is not None and not view2.compacted_now
        assert view2.projection.projection_id == view1.projection.projection_id
        active = await harness.repo.get_active(thread_id)
        assert active is not None and active.projection_id == view1.projection.projection_id
        failures = harness.failed(await harness.archive.list_records(session_id))
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_build_failed"
        assert failures[0].payload["fallback_view"] == "previous_projection"

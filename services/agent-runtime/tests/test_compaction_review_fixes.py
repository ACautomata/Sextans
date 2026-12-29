from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4, uuid5

import pytest
from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.compaction.model import (
    PROJECTION_NAMESPACE,
    CompactionConfig,
    ContextProjection,
)
from runtime.app.compaction.policy import CompactionPolicy
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.compaction.validation import ProjectionValidator
from runtime.app.context import ContextBudget
from runtime.app.context_assembly import PromptAssembler
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.metrics import RuntimeMetrics
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from testsupport.compaction_fakes import ScriptedCompactionModel


class EmptySequenceLookup:
    async def sequences_for(
        self,
        session_id: UUID,
        record_ids: list[UUID],
        *,
        actor_kind: str,
        actor_id: str,
    ) -> dict[UUID, int]:
        return {}


class SlowProjectionRepository:
    """Delegating repository wrapper that slows critical-path persistence calls."""

    def __init__(self, inner: InMemoryProjectionRepository, delays: dict[str, float]) -> None:
        self._inner = inner
        self._delays = delays

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def get_active(self, thread_id: str) -> ContextProjection | None:
        await asyncio.sleep(self._delays.get("get_active", 0.0))
        return await self._inner.get_active(thread_id)

    async def activate(self, thread_id: str, projection_id: UUID) -> None:
        await asyncio.sleep(self._delays.get("activate", 0.0))
        await self._inner.activate(thread_id, projection_id)

    async def save_circuit(self, circuit: Any) -> None:
        await asyncio.sleep(self._delays.get("save_circuit", 0.0))
        await self._inner.save_circuit(circuit)


class VersionCorruptingRepository:
    def __init__(self, inner: InMemoryProjectionRepository, version: str) -> None:
        self._inner = inner
        self._version = version

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def get_projection(self, projection_id: UUID) -> ContextProjection | None:
        row = await self._inner.get_projection(projection_id)
        if row is None:
            return None
        return replace(row, algorithm_version=self._version)


class ReviewFixtures:
    """Shared builders and metric readers for review-fix behavior tests."""

    def build_history(
        self, prefix_chars: int, filler_count: int, filler_chars: int
    ) -> list[AnyMessage]:
        messages: list[AnyMessage] = [
            HumanMessage(
                content="初始任务约束：只能使用水系溶剂，实验温度不得超过 60 度。"
                + "开" * prefix_chars,
                id="msg-opening",
            )
        ]
        for index in range(filler_count):
            messages.append(
                HumanMessage(
                    content=f"第{index}轮补充：历史讨论细节" + f"资{index}" * filler_chars,
                    id=f"msg-old-{index}",
                )
            )
            messages.append(
                AIMessage(
                    content=f"第{index}轮回答：旧结论摘要" + "答" * (filler_chars // 2),
                    id=f"ai-old-{index}",
                )
            )
        messages.append(HumanMessage(content="最新问题：当前浓度是多少？", id="msg-latest"))
        return messages

    def make_state(
        self, session_id: UUID, messages: list[AnyMessage]
    ) -> dict[str, Any]:
        return {
            "messages": messages,
            "session_id": str(session_id),
            "thread_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-compact-review",
            "request_id": "req-compact-review",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }

    def make_compactor(
        self,
        *,
        budget: ContextBudget,
        repo: Any,
        archive: InMemoryArchiveRecorder,
        sequence_lookup: Any | None = None,
        config: CompactionConfig | None = None,
    ) -> tuple[ContextCompactor, ArchiveCapture]:
        capture = ArchiveCapture(archive)
        compactor = ContextCompactor(
            config=config or CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=repo,
            sequence_lookup=sequence_lookup or RecorderArchiveSequenceLookup(archive),
            trajectory=capture,
            context_budget=budget,
            content_reader=TrajectoryContentReader(archive),
            algorithm_registry=AlgorithmRegistry.default(budget),
        )
        return compactor, capture

    def metric_sum(self, name: str) -> float:
        body = RuntimeMetrics.service().render()
        prefix = f"{name}_sum{{"
        return sum(
            float(line.rsplit(" ", 1)[1])
            for line in body.splitlines()
            if line.startswith(prefix) and 'outcome="success"' in line
        )


class VersionedMarkerAlgorithm:
    """Custom versioned algorithm owning its hash and render rules (no inheritance)."""

    def __init__(self, budget: ContextBudget, version: str, marker: str) -> None:
        self._inner = ProjectionBuilder(budget, algorithm_version=version)
        self._version = version
        self._marker = marker
        self._budget = budget

    @property
    def version(self) -> str:
        return self._version

    def content_hash_for(
        self,
        *,
        algorithm_version: str,
        session_id: UUID,
        thread_id: str,
        from_seq: int,
        to_seq: int,
        tail_start_message_id: str | None,
        covered_message_ids: Any,
        head_opening: str,
        slots: Any,
    ) -> str:
        base = self._inner.content_hash_for(
            algorithm_version=algorithm_version,
            session_id=session_id,
            thread_id=thread_id,
            from_seq=from_seq,
            to_seq=to_seq,
            tail_start_message_id=tail_start_message_id,
            covered_message_ids=covered_message_ids,
            head_opening=head_opening,
            slots=slots,
        )
        return hashlib.sha256(f"{self._marker}:{base}".encode()).hexdigest()

    def render_text_for(
        self,
        *,
        content_hash: str,
        from_seq: int,
        to_seq: int,
        tail_start_sequence: int | None,
        tail_start_message_id: str | None,
        covered_count: int,
        head_opening: str,
        opening_record_id: UUID | None,
        opening_sequence: int | None,
        algorithm_version: str = "context-projection-v2",
        ledger_body: str = "",
        evidence_body: str = "",
    ) -> str:
        base = self._inner.render_text_for(
            content_hash=content_hash,
            from_seq=from_seq,
            to_seq=to_seq,
            tail_start_sequence=tail_start_sequence,
            tail_start_message_id=tail_start_message_id,
            covered_count=covered_count,
            head_opening=head_opening,
            opening_record_id=opening_record_id,
            opening_sequence=opening_sequence,
            algorithm_version=algorithm_version,
            ledger_body=ledger_body,
            evidence_body=evidence_body,
        )
        return f"{self._marker}\n{base}"

    def build(self, data: Any) -> Any:
        projection, slots = self._inner.build(data)
        content_hash = self.content_hash_for(
            algorithm_version=self.version,
            session_id=data.scope.session_id,
            thread_id=data.scope.thread_id,
            from_seq=data.from_seq,
            to_seq=data.to_seq,
            tail_start_message_id=data.tail_start_message_id,
            covered_message_ids=projection.covered_message_ids,
            head_opening=projection.head_opening,
            slots=slots,
        )
        head_slot = next(s for s in slots if s.slot_key == "head_opening")
        opening_record_id = head_slot.record_ids[0] if head_slot.record_ids else None
        opening_sequence = head_slot.from_seq if opening_record_id is not None else None
        content_text = self.render_text_for(
            content_hash=content_hash,
            from_seq=projection.from_seq,
            to_seq=projection.to_seq,
            tail_start_sequence=projection.tail_start_sequence,
            tail_start_message_id=projection.tail_start_message_id,
            covered_count=len(projection.covered_message_ids),
            head_opening=projection.head_opening,
            opening_record_id=opening_record_id,
            opening_sequence=opening_sequence,
            algorithm_version=self.version,
            ledger_body=next(
                (s.body for s in slots if s.slot_key == "constraint_ledger"), ""
            ),
            evidence_body=next(
                (s.body for s in slots if s.slot_key == "evidence"), ""
            ),
        )
        projection_id = uuid5(
            PROJECTION_NAMESPACE, f"{data.scope.thread_id}:{content_hash}"
        )
        message = projection.to_message().model_copy(update={"content": content_text})
        return (
            replace(
                projection,
                projection_id=projection_id,
                content_hash=content_hash,
                content_text=content_text,
                token_count=self._budget.estimate_message(message),
            ),
            slots,
        )


class TestCandidateBuildFailureAccounting:
    async def test_unresolved_covered_sequences_write_failure_audit_and_circuit_count(
        self,
    ) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=2000)
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        compactor, _ = fixtures.make_compactor(
            budget=budget,
            repo=repo,
            archive=archive,
            sequence_lookup=EmptySequenceLookup(),
        )
        session_id = uuid4()
        messages = fixtures.build_history(200, 12, 40)
        state = fixtures.make_state(session_id, messages)

        view = await compactor.view_for(state, "系统提示", [], thread_id=str(session_id))

        assert view is None or view.compacted_now is False
        records = await archive.list_records(session_id)
        assert [r for r in records if r.kind == "context.compacted"] == []
        failures = [r for r in records if r.kind == "context.compaction.failed"]
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_build_failed"
        circuit = await repo.load_circuit(str(session_id))
        assert circuit is not None
        assert circuit.consecutive_failures == 1

    async def test_normal_untriggered_noop_is_not_counted_as_failure(self) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=12000)
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        compactor, _ = fixtures.make_compactor(budget=budget, repo=repo, archive=archive)
        session_id = uuid4()
        messages = [
            HumanMessage(content="短问题", id="short-u"),
            AIMessage(content="短回答", id="short-a"),
        ]
        view = await compactor.view_for(
            fixtures.make_state(session_id, messages),
            "系统提示",
            [],
            thread_id=str(session_id),
        )
        assert view is None
        records = await archive.list_records(session_id)
        assert [r for r in records if r.kind == "context.compaction.failed"] == []
        circuit = await repo.load_circuit(str(session_id))
        assert circuit is None or circuit.consecutive_failures == 0


class TestCompactionCriticalPathTiming:
    async def test_duration_covers_reads_activation_and_circuit_persistence(self) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=2000)
        archive = InMemoryArchiveRecorder()
        repo = SlowProjectionRepository(
            InMemoryProjectionRepository(),
            {"get_active": 0.03, "activate": 0.04, "save_circuit": 0.04},
        )
        compactor, _ = fixtures.make_compactor(budget=budget, repo=repo, archive=archive)
        session_id = uuid4()
        state = fixtures.make_state(session_id, fixtures.build_history(200, 12, 40))

        before_sum = fixtures.metric_sum("sextans_compaction_duration_seconds")
        view = await compactor.view_for(state, "系统提示", [], thread_id=str(session_id))
        after_sum = fixtures.metric_sum("sextans_compaction_duration_seconds")

        assert view is not None and view.compacted_now is True
        records = await archive.list_records(session_id)
        compacted = [r for r in records if r.kind == "context.compacted"]
        assert len(compacted) == 1
        duration_ms = float(compacted[0].payload["duration_ms"])
        assert duration_ms >= 105.0
        assert (after_sum - before_sum) * 1000 >= duration_ms - 1.0

    async def test_activate_failure_never_emits_context_compacted_audit(self) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=2000)
        archive = InMemoryArchiveRecorder()
        inner = InMemoryProjectionRepository()
        repo = SlowProjectionRepository(inner, {})

        async def broken_activate(thread_id: str, projection_id: UUID) -> None:
            raise ConnectionError("activate unavailable")

        repo.activate = broken_activate  # type: ignore[method-assign]
        compactor, _ = fixtures.make_compactor(budget=budget, repo=repo, archive=archive)
        session_id = uuid4()
        state = fixtures.make_state(session_id, fixtures.build_history(200, 12, 40))

        view = await compactor.view_for(state, "系统提示", [], thread_id=str(session_id))

        assert view is None or view.compacted_now is False
        records = await archive.list_records(session_id)
        assert [r for r in records if r.kind == "context.compacted"] == []
        failures = [r for r in records if r.kind == "context.compaction.failed"]
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_persist_failed"
        assert await inner.get_active(str(session_id)) is None


class TestVersionDispatchedValidation:
    async def test_custom_algorithm_hash_and_render_validate_via_version_interface(
        self,
    ) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=2000)
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        custom = VersionedMarkerAlgorithm(budget, "context-projection-v9", "CUSTOM-MARK-V9")
        registry = AlgorithmRegistry((custom,), default_version=custom.version)
        capture = ArchiveCapture(archive)
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=repo,
            sequence_lookup=RecorderArchiveSequenceLookup(archive),
            trajectory=capture,
            context_budget=budget,
            content_reader=TrajectoryContentReader(capture),
            algorithm_registry=registry,
        )
        session_id = uuid4()
        view = await compactor.view_for(
            fixtures.make_state(session_id, fixtures.build_history(200, 12, 40)),
            "系统提示",
            [],
            thread_id=str(session_id),
        )
        assert view is not None and view.compacted_now is True
        assert view.projection.algorithm_version == "context-projection-v9"
        assert view.projection.content_text.startswith("CUSTOM-MARK-V9\n")
        active = await repo.get_active(str(session_id))
        assert active is not None
        assert active.projection_id == view.projection.projection_id
        failures = [
            r
            for r in await archive.list_records(session_id)
            if r.kind == "context.compaction.failed"
        ]
        assert failures == []

    async def test_unknown_persisted_algorithm_version_falls_back_safely(self) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=2000)
        archive = InMemoryArchiveRecorder()
        inner = InMemoryProjectionRepository()
        repo = VersionCorruptingRepository(inner, "context-projection-unregistered")
        compactor, _ = fixtures.make_compactor(budget=budget, repo=repo, archive=archive)
        session_id = uuid4()

        view = await compactor.view_for(
            fixtures.make_state(session_id, fixtures.build_history(200, 12, 40)),
            "系统提示",
            [],
            thread_id=str(session_id),
        )

        assert view is None or view.compacted_now is False
        records = await archive.list_records(session_id)
        failures = [r for r in records if r.kind == "context.compaction.failed"]
        assert len(failures) == 1
        assert failures[0].payload["reason_code"] == "projection_validation_failed"
        assert failures[0].payload["detail"] == "unknown_algorithm_version"


class SchemaHeavyToolsBuilder:
    """Builds deterministic tool catalogs whose JSON schemas consume many tokens."""

    def schemas(self, count: int = 4, repeat: int = 10) -> list[dict[str, Any]]:
        return [
            {
                "name": f"heavy_tool_{i}",
                "description": f"工具{i}用于精确控制电解液配方参数。" + (
                    "参数说明与边界条件" * repeat
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        f"param_{j}": {
                            "type": "string",
                            "description": f"参数{j}说明" + "细" * 40,
                        }
                        for j in range(6)
                    },
                },
            }
            for i in range(count)
        ]

    def tool_definitions(self, count: int = 4, repeat: int = 10) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name=item["name"],
                mcp_server="runtime",
                description=item["description"],
                args_schema=item["parameters"],
            )
            for item in self.schemas(count, repeat)
        ]


class TestSchemaTokenBudgetGates:
    async def test_schema_push_over_budget_rejects_new_candidate_without_activation(
        self,
    ) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=3000, tool_output_max_chars=12000)
        policy = CompactionPolicy(CompactionConfig(), budget)
        schemas = SchemaHeavyToolsBuilder().schemas(4)
        session_id = uuid4()
        messages = fixtures.build_history(100, 30, 60)
        state = fixtures.make_state(session_id, messages)
        system_prompt = "系统提示：研发助手。"

        control_archive = InMemoryArchiveRecorder()
        control_compactor, _ = fixtures.make_compactor(
            budget=budget, repo=InMemoryProjectionRepository(), archive=control_archive
        )
        control_view = await control_compactor.view_for(
            dict(state), system_prompt, [], thread_id=str(session_id)
        )
        assert control_view is not None and control_view.compacted_now is True
        body_tokens = sum(budget.estimate_message(m) for m in control_view.messages)
        schema_tokens = budget.estimate_text(
            json.dumps(schemas, ensure_ascii=False, default=str)
        )
        overhead = budget.message_overhead_tokens
        assert body_tokens + overhead < budget.input_budget_tokens
        assert (
            body_tokens + schema_tokens + budget.estimate_text(system_prompt) + 2 * overhead
            > budget.input_budget_tokens
        )

        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        compactor, _ = fixtures.make_compactor(budget=budget, repo=repo, archive=archive)
        view = await compactor.view_for(
            dict(state), system_prompt, schemas, thread_id=str(session_id)
        )

        assert await repo.get_active(str(session_id)) is None
        records = await archive.list_records(session_id)
        assert [r for r in records if r.kind == "context.compacted"] == []
        assert view is None or (
            policy.estimate_prompt_tokens(view.system_prompt, schemas, view.messages)
            <= budget.input_budget_tokens
        )

    async def test_previous_view_fallback_never_exceeds_total_budget_with_schemas(
        self,
    ) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(
            max_tokens=3000,
            tool_output_max_chars=12000,
            mcp_tool_names=frozenset({"mcp_big_tool"}),
        )
        policy = CompactionPolicy(CompactionConfig(), budget)
        session_id = uuid4()
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        first_compactor, _ = fixtures.make_compactor(
            budget=budget, repo=repo, archive=archive
        )
        state1 = fixtures.make_state(
            session_id, fixtures.build_history(100, 12, 40)
        )
        view1 = await first_compactor.view_for(
            dict(state1), "系统提示", [], thread_id=str(session_id), trigger_source="manual"
        )
        assert view1 is not None and view1.compacted_now is True

        messages2 = [
            *state1["messages"],
            HumanMessage(content="请调用工具继续。", id="mcp-human-before"),
            AIMessage(
                content="",
                id="mcp-ai-big",
                tool_calls=[{"name": "mcp_big_tool", "args": {}, "id": "mcp-call-big"}],
            ),
            ToolMessage(
                content="数" * 9000,
                tool_call_id="mcp-call-big",
                id="mcp-tool-big",
                name="mcp_big_tool",
            ),
        ]
        state2 = {**state1, "messages": messages2}
        failing_compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=repo,
            sequence_lookup=EmptySequenceLookup(),
            trajectory=ArchiveCapture(archive),
            context_budget=budget,
            content_reader=TrajectoryContentReader(archive),
            algorithm_registry=AlgorithmRegistry.default(budget),
        )
        schemas = SchemaHeavyToolsBuilder().schemas(1)

        view = await failing_compactor.view_for(
            state2,
            "系统提示",
            schemas,
            thread_id=str(session_id),
            trigger_source="manual",
        )

        if view is not None:
            assert view.projection.projection_id == view1.projection.projection_id
            assert (
                policy.estimate_prompt_tokens(view.system_prompt, schemas, view.messages)
                <= budget.input_budget_tokens
            )
        records = await archive.list_records(session_id)
        assert len([r for r in records if r.kind == "context.compacted"]) == 1

    async def test_validator_token_limit_gate_includes_tool_schemas(self) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=3000, tool_output_max_chars=12000)
        schemas = SchemaHeavyToolsBuilder().schemas(4)
        session_id = uuid4()
        messages = fixtures.build_history(100, 30, 60)
        state = fixtures.make_state(session_id, messages)
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        compactor, _ = fixtures.make_compactor(budget=budget, repo=repo, archive=archive)
        view = await compactor.view_for(
            dict(state), "系统提示：研发助手。", [], thread_id=str(session_id)
        )
        assert view is not None and view.compacted_now is True
        persisted = view.projection
        slots = await repo.slots_for(persisted.projection_id)
        offset = persisted.locate_tail(messages)
        assert offset is not None
        tail_messages = budget.normalize_tool_outputs(messages[offset:])
        view_body_tokens = (
            budget.message_overhead_tokens
            + budget.estimate_text("系统提示：研发助手。")
            + sum(budget.estimate_message(m) for m in [persisted.to_message(), *tail_messages])
        )
        assert view_body_tokens <= budget.input_budget_tokens

        validator = ProjectionValidator(
            budget, RecorderArchiveSequenceLookup(archive), AlgorithmRegistry.default(budget)
        )
        result = await validator.validate(
            persisted,
            slots,
            candidate=persisted,
            messages=messages,
            tail_messages=tail_messages,
            system_prompt="系统提示：研发助手。",
            previous_active=None,
            schemas=schemas,
        )

        assert result.ok is False
        assert result.code == "token_limit_exceeded"

    async def test_schema_heavy_run_turn_never_sends_over_budget_projection(self) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=3000, tool_output_max_chars=12000)
        definitions = SchemaHeavyToolsBuilder().tool_definitions(4)
        catalog = ToolCatalog(definitions)
        model = ScriptedCompactionModel(default_reply="已完成", reply_id_prefix="ai-heavy")
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        graph = ReActGraph(
            model,
            tools={},
            catalog=catalog,
            checkpointer=InMemorySaver(),
            context_budget=budget,
            archive=archive,
            events=NullEventWriter(),
            compaction_config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            projection_repository=repo,
        ).compile()
        session_id = uuid4()
        state = {
            **fixtures.make_state(session_id, fixtures.build_history(100, 30, 60)),
            "allowed_tools": [definition.name for definition in definitions],
            "active_skills": [],
            "available_skills": [],
        }

        await graph.ainvoke(state, config={"configurable": {"thread_id": str(session_id)}})

        assert len(model.seen) == 1
        sent = model.seen[0]
        total_tokens = sum(budget.estimate_message(m) for m in sent) + budget.estimate_text(
            json.dumps(catalog.tool_schemas(), ensure_ascii=False, default=str)
        )
        assert total_tokens <= budget.input_budget_tokens
        records = await archive.list_records(session_id)
        assert [r for r in records if r.kind == "context.compacted"] == []
        assert await repo.get_active(str(session_id)) is None


class MissingReferenceTrajectory:
    """Trajectory recorder wrapper whose message references cannot be resolved."""

    def __init__(self, inner: ArchiveCapture) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def reference_for_message(self, state: dict[str, Any], message: Any) -> None:
        return None


class TestProjectionTailTrimAudit:
    def _oversized_tool_history(self, tool_chars: int = 20000) -> list[BaseMessage]:
        payload = json.dumps({"ok": True, "data": "x" * tool_chars})
        return [
            HumanMessage(
                content="初始约束：水系体系，温度不超过 50 度。" + "开" * 80,
                id="tail-open",
            ),
            *[
                msg
                for index in range(10)
                for msg in (
                    HumanMessage(
                        content=f"历史第{index}轮约束 " + "资" * 120,
                        id=f"tail-h-{index}",
                    ),
                    AIMessage(
                        content=f"历史结论{index} " + "答" * 80,
                        id=f"tail-a-{index}",
                    ),
                )
            ],
            AIMessage(
                content="",
                id="tail-ai-call",
                tool_calls=[
                    {"name": "local_probe", "args": {"q": "参数"}, "id": "call-tail-1"}
                ],
            ),
            ToolMessage(
                content=payload,
                tool_call_id="call-tail-1",
                name="local_probe",
                id="tail-tool-1",
            ),
            HumanMessage(content="最新问题：根据工具结果回答", id="tail-latest"),
        ]

    def _assembler(
        self,
        *,
        budget: ContextBudget,
        compaction: ContextCompactor | None,
        trajectory: Any,
        archive: InMemoryArchiveRecorder,
    ) -> PromptAssembler:
        skills = SkillRegistry.default()
        return PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            budget,
            trajectory,
            compaction=compaction,
        )

    async def test_new_projection_oversized_non_mcp_tail_emits_context_trimmed(
        self,
    ) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=6000, tool_output_max_chars=2000)
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        model = ScriptedCompactionModel(default_reply="根据尾部回答", reply_id_prefix="ai-tail")
        graph = ReActGraph(
            model,
            tools={},
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=budget,
            archive=archive,
            events=NullEventWriter(),
            compaction_config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            projection_repository=repo,
        ).compile()
        session_id = uuid4()
        messages = self._oversized_tool_history(20000)
        state = {
            **fixtures.make_state(session_id, messages),
            "active_skills": [],
            "available_skills": [],
        }

        await graph.ainvoke(state, config={"configurable": {"thread_id": str(session_id)}})

        assert len(model.seen) == 1
        sent = model.seen[0]
        derived = [m for m in sent if m.additional_kwargs.get("derived_context")]
        assert len(derived) == 1, "scenario must exercise the projection view path"
        sent_tool = next(
            (m for m in sent if isinstance(m, ToolMessage) and m.id == "tail-tool-1"),
            None,
        )
        assert sent_tool is not None
        assert str(sent_tool.content) != messages[-2].content, (
            "tail tool output must actually be shortened in the prompt copy"
        )

        records = await archive.list_records(session_id)
        trims = [r for r in records if r.kind == "context.trimmed"]
        assert len(trims) == 1, "prompt-side tail shortening must append context.trimmed"
        payload = trims[0].payload
        assert payload["prompt_trimmed"] is True
        assert payload["raw_records_retained"] is True
        assert payload["truncated_messages"] == 1
        assert payload["dropped_messages"] == 0
        matching = [
            item
            for item in payload["omitted_records"]
            if item["message_id"] == "tail-tool-1"
        ]
        assert len(matching) == 1
        assert matching[0]["omitted"] is False
        assert matching[0]["truncated"] is True
        assert matching[0]["original_chars"] == len(messages[-2].content)
        referenced = {str(ref) for ref in trims[0].references}
        assert matching[0]["record_id"] in referenced
        archived_ids = {str(r.id) for r in records}
        assert {str(ref) for ref in trims[0].references} <= archived_ids

        requests = [r for r in records if r.kind == "model.request"]
        assert len(requests) == 1
        assert requests[0].payload["prompt_trimmed"] is True
        assert set(requests[0].payload["context_trim_record_ids"]) == referenced

    async def test_previous_view_fallback_tail_shortening_is_audited(self) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=6000, tool_output_max_chars=2000)
        session_id = uuid4()
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        first_compactor, capture = fixtures.make_compactor(
            budget=budget, repo=repo, archive=archive
        )
        small_history = fixtures.build_history(100, 10, 60)
        state1 = fixtures.make_state(session_id, small_history)
        view1 = await first_compactor.view_for(
            state1, "系统提示：研发助手。", [], thread_id=str(session_id), trigger_source="manual"
        )
        assert view1 is not None and view1.compacted_now is True

        messages2 = [
            *state1["messages"],
            AIMessage(
                content="",
                id="fallback-ai-call",
                tool_calls=[
                    {"name": "local_probe", "args": {"q": "x"}, "id": "call-fb-1"}
                ],
            ),
            ToolMessage(
                content="参" * 8000,
                tool_call_id="call-fb-1",
                name="local_probe",
                id="fallback-tool-1",
            ),
            HumanMessage(content="再确认一次", id="fallback-human"),
        ]
        state2 = {**state1, "messages": messages2}
        failing_compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=repo,
            sequence_lookup=EmptySequenceLookup(),
            trajectory=capture,
            context_budget=budget,
            content_reader=TrajectoryContentReader(archive),
            algorithm_registry=AlgorithmRegistry.default(budget),
        )
        assembler = self._assembler(
            budget=budget,
            compaction=failing_compactor,
            trajectory=capture,
            archive=archive,
        )

        assembly = await assembler.assemble(
            state2, [], force_compaction=True
        )

        assert assembly.projection is not None
        assert assembly.projection.projection_id == view1.projection.projection_id
        assert assembly.prompt_trimmed is True
        assert any(
            item.message_id == "fallback-tool-1" and item.truncated and not item.omitted
            for item in assembly.trim.records
        )
        request_payload = assembly.request_payload([])
        assert request_payload["prompt_trimmed"] is True
        assert request_payload["context_trim_record_ids"]

    async def test_projection_tail_shortening_without_reference_fails_closed(
        self,
    ) -> None:
        fixtures = ReviewFixtures()
        budget = ContextBudget(max_tokens=6000, tool_output_max_chars=2000)
        session_id = uuid4()
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        compactor, capture = fixtures.make_compactor(
            budget=budget, repo=repo, archive=archive
        )
        messages = self._oversized_tool_history(20000)
        state = fixtures.make_state(session_id, messages)
        assembler = self._assembler(
            budget=budget,
            compaction=compactor,
            trajectory=MissingReferenceTrajectory(capture),
            archive=archive,
        )

        with pytest.raises(ArchiveUnavailable):
            await assembler.assemble(state, [], force_compaction=True)

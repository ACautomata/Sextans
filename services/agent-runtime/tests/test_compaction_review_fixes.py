from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4, uuid5

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.compaction.model import (
    PROJECTION_NAMESPACE,
    CompactionConfig,
    ContextProjection,
)
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.context import ContextBudget
from runtime.app.metrics import RuntimeMetrics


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

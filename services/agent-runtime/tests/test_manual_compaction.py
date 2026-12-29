from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from langchain_core.messages import BaseMessage, HumanMessage
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.context import ContextBudget


class ManualCompactionFixtureBuilder:
    def compactor(
        self,
        *,
        max_tokens: int = 20000,
        archive: InMemoryArchiveRecorder | None = None,
        repo: InMemoryProjectionRepository | None = None,
        capture: ArchiveCapture | None = None,
    ) -> tuple[ContextCompactor, InMemoryArchiveRecorder, InMemoryProjectionRepository]:
        recorder = archive or InMemoryArchiveRecorder()
        repository = repo or InMemoryProjectionRepository()
        budget = ContextBudget(max_tokens=max_tokens, tool_output_max_chars=12000)
        shared_capture = capture or ArchiveCapture(recorder, max_retries=0)
        instance = ContextCompactor(
            config=CompactionConfig(
                trigger_fraction=0.70,
                tail_fraction=0.20,
                failure_threshold=3,
            ),
            repository=repository,
            sequence_lookup=RecorderArchiveSequenceLookup(recorder),
            trajectory=shared_capture,
            context_budget=budget,
                       content_reader=TrajectoryContentReader(shared_capture),
                       algorithm_registry=AlgorithmRegistry.default(budget),
        )
        return instance, recorder, repository

    @staticmethod
    def state(
        session_id: UUID,
        messages: list[BaseMessage],
        *,
        tenant_id: UUID | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state: dict[str, Any] = {
            "messages": list(messages),
            "session_id": str(session_id),
            "tenant_id": str(tenant_id or uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-manual-1",
            "request_id": "req-manual-1",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        if extra:
            state.update(extra)
        return state

    @staticmethod
    def history(count: int = 8, filler_chars: int = 60) -> list[BaseMessage]:
        messages: list[BaseMessage] = [
            HumanMessage(
                content="初始约束：固化温度不得超过 60 度，只用水系溶剂。",
                id="manual-msg-opening",
            )
        ]
        for index in range(count):
            messages.append(
                HumanMessage(
                    content=f"第{index}轮约束：压力上限 {10 + index} MPa。" + "细" * filler_chars,
                    id=f"manual-msg-{index}",
                )
            )
        messages.append(HumanMessage(content="最新指令：汇总当前结论。", id="manual-msg-tail"))
        return messages

    @staticmethod
    def slot_bodies(
        slots: tuple[Any, ...],
    ) -> dict[str, str]:
        return {slot.slot_key: slot.body for slot in slots}


_builder = ManualCompactionFixtureBuilder()
make_compactor = _builder.compactor
make_state = _builder.state
history = _builder.history
slot_bodies = _builder.slot_bodies


class TestManualCompactionUseCase:
    async def test_below_threshold_compacts_as_manual_with_focus_metadata_only(self) -> None:
        compactor, archive, repo = make_compactor(max_tokens=2500)
        auto_control, _, _ = make_compactor(max_tokens=2500)
        session_id = uuid4()
        thread_id = str(session_id)
        messages = history(count=8, filler_chars=120)
        # Precondition: auto path stays below the 0.70 trigger and does not compact.
        auto_view = await auto_control.view_for(
            make_state(session_id, messages), "系统提示", [], trigger_source="auto"
        )
        assert auto_view is None
        state = make_state(session_id, messages)
        checkpoint_before = [(m.id, m.content) for m in state["messages"]]
        focus_marker = "FOCUS-ONLY-90C-KEEP-DETAILS"

        view = await compactor.view_for(
            state,
            "系统提示",
            [],
            thread_id=thread_id,
            trigger_source="manual",
            focus=focus_marker,
        )

        assert view is not None and view.compacted_now is True
        assert view.projection.trigger_source == "manual"
        assert view.projection.audit_metadata["focus"] == focus_marker
        assert focus_marker not in view.projection.content_text
        active = await repo.get_active(thread_id)
        assert active is not None and active.projection_id == view.projection.projection_id
        assert active.trigger_source == "manual"
        assert active.audit_metadata["focus"] == focus_marker
        compacted_events = [
            r for r in await archive.list_records(session_id) if r.kind == "context.compacted"
        ]
        assert len(compacted_events) == 1
        assert compacted_events[0].payload["trigger_source"] == "manual"
        assert compacted_events[0].payload["focus"] == focus_marker
        assert [(m.id, m.content) for m in state["messages"]] == checkpoint_before

    async def test_manual_and_auto_same_input_produce_identical_projection_content(self) -> None:
        shared_archive = InMemoryArchiveRecorder()
        shared_capture = ArchiveCapture(shared_archive, max_retries=0)
        auto_compactor, _, auto_repo = make_compactor(
            max_tokens=4000, archive=shared_archive, capture=shared_capture
        )
        manual_compactor, _, manual_repo = make_compactor(
            max_tokens=4000, archive=shared_archive, capture=shared_capture
        )
        session_id = uuid4()
        thread_id = str(session_id)
        history_messages = history(count=12, filler_chars=300)
        tenant_id = uuid4()

        auto_view = await auto_compactor.view_for(
            make_state(session_id, history_messages, tenant_id=tenant_id),
            "系统提示",
            [],
            thread_id=thread_id,
            trigger_source="auto",
        )
        manual_view = await manual_compactor.view_for(
            make_state(session_id, history_messages, tenant_id=tenant_id),
            "系统提示",
            [],
            thread_id=thread_id,
            trigger_source="manual",
            focus="检查溶剂上限",
        )

        assert auto_view is not None and auto_view.compacted_now is True
        assert manual_view is not None and manual_view.compacted_now is True
        assert manual_view.projection.content_hash == auto_view.projection.content_hash
        assert manual_view.projection.content_text == auto_view.projection.content_text
        assert manual_view.projection.from_seq == auto_view.projection.from_seq
        assert manual_view.projection.to_seq == auto_view.projection.to_seq
        assert (
            manual_view.projection.covered_message_ids
            == auto_view.projection.covered_message_ids
        )
        manual_slots = await manual_repo.slots_for(manual_view.projection.projection_id)
        auto_slots = await auto_repo.slots_for(auto_view.projection.projection_id)
        assert slot_bodies(manual_slots) == slot_bodies(auto_slots)
        assert manual_view.projection.trigger_source == "manual"
        assert auto_view.projection.trigger_source == "auto"
        assert "focus" not in auto_view.projection.audit_metadata
        assert manual_view.projection.audit_metadata["focus"] == "检查溶剂上限"
        assert "检查溶剂上限" not in manual_view.projection.content_text

    async def test_repeated_manual_trigger_is_idempotent_and_watermark_never_regresses(
        self,
    ) -> None:
        compactor, archive, repo = make_compactor(max_tokens=2500)
        session_id = uuid4()
        thread_id = str(session_id)
        messages = history(count=8, filler_chars=120)
        state = make_state(session_id, messages)

        first = await compactor.view_for(
            state, "系统提示", [], thread_id=thread_id, trigger_source="manual", focus="节点A"
        )
        assert first is not None and first.compacted_now is True
        first_projection = first.projection

        second = await compactor.view_for(
            dict(state), "系统提示", [], thread_id=thread_id,
            trigger_source="manual", focus="节点A",
        )
        assert second is not None and second.compacted_now is False
        assert second.projection.projection_id == first_projection.projection_id
        assert second.projection.to_seq == first_projection.to_seq
        active = await repo.get_active(thread_id)
        assert active is not None and active.projection_id == first_projection.projection_id
        compacted_events = [
            r for r in await archive.list_records(session_id) if r.kind == "context.compacted"
        ]
        assert len(compacted_events) == 1

        grown = dict(state)
        grown["messages"] = [
            *state["messages"],
            HumanMessage(content="追加约束：压力不得超过 5 MPa。" + "压" * 80, id="manual-extra-1"),
            HumanMessage(content="追加证据：实测压力为 3.2 MPa。" + "测" * 80, id="manual-extra-2"),
            HumanMessage(content="最新追加：继续下一步。", id="manual-extra-3"),
        ]
        third = await compactor.view_for(
            grown, "系统提示", [], thread_id=thread_id,
            trigger_source="manual", focus="节点B",
        )
        assert third is not None and third.compacted_now is True
        assert third.projection.to_seq > first_projection.to_seq
        assert third.projection.covered_count >= first_projection.covered_count
        assert third.projection.audit_metadata["focus"] == "节点B"
        advanced_active = await repo.get_active(thread_id)
        assert advanced_active is not None
        assert advanced_active.projection_id == third.projection.projection_id

        await repo.activate(thread_id, first_projection.projection_id)
        after_stale = await repo.get_active(thread_id)
        assert after_stale is not None
        assert after_stale.projection_id == advanced_active.projection_id
        assert after_stale.to_seq == advanced_active.to_seq

        compacted_after = [
            r for r in await archive.list_records(session_id) if r.kind == "context.compacted"
        ]
        assert len(compacted_after) == 2
        assert [r.payload["trigger_source"] for r in compacted_after] == ["manual", "manual"]
        assert [r.payload["focus"] for r in compacted_after] == ["节点A", "节点B"]

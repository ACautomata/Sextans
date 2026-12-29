from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.memory import InMemoryArchiveRecorder
from runtime.app.archive.model import ArchiveActor, ArchiveRecord
from runtime.app.compaction.model import (
    BackfillRequest,
    CompactionConfig,
    CompactionScope,
    ProjectionBuildInput,
    ProjectionRebuildError,
    RebuildRequest,
    UnknownAlgorithmVersionError,
)
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.rebuild import ProjectionRebuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.timeline import CanonicalTimeline
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.compaction.validation import ProjectionValidator
from runtime.app.context import ContextBudget
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from sextans.contracts import RuntimeMessage, RuntimeRunRequest


class RebuildFixtures:
    def actor(self, session_id: UUID) -> ArchiveActor:
        return ArchiveActor(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(session_id),
            run_id="run-rebuild-test",
            kind="main_assistant",
            id="main",
        )

    def record(
        self,
        session_id: UUID,
        sequence: int,
        kind: str,
        payload: dict,
        *,
        actor: ArchiveActor | None = None,
    ) -> ArchiveRecord:
        return ArchiveRecord(
            id=uuid4(),
            sequence=sequence,
            actor=actor or self.actor(session_id),
            kind=kind,
            payload=payload,
            payload_text=str(payload),
            sha256=f"{sequence:064d}",
            integrity="complete",
            source="raw_runtime",
            created_at=datetime.now(UTC),
        )


fixtures = RebuildFixtures()


class TestAlgorithmRegistry:
    def test_default_and_bumped_versions_resolve_and_tag_projections(self) -> None:
        budget = ContextBudget(max_tokens=6000)
        session_id = uuid4()
        scope = CompactionScope(session_id, str(session_id), "main_assistant", "main")
        opening = HumanMessage(content="研发目标：固化评估。必须控制在 80 度以内。", id="m-open")
        covered = (
            opening,
            AIMessage(content="已确认采用方法 B。", id="m-ai"),
            ToolMessage(content="压力 3 MPa，温度 62 度。", tool_call_id="tc-1", id="m-tool"),
        )
        records = (
            fixtures.record(
                session_id,
                1,
                "user.input",
                {"message": opening.model_dump(mode="json")},
            ),
            fixtures.record(
                session_id,
                2,
                "model.response",
                {"message": covered[1].model_dump(mode="json")},
            ),
            fixtures.record(
                session_id,
                3,
                "tool.result",
                {
                    "tool_call_id": "tc-1",
                    "output": {"value": "压力 3 MPa，温度 62 度。"},
                    "message": covered[2].model_dump(mode="json"),
                },
            ),
        )
        build_input = ProjectionBuildInput(
            scope=scope,
            opening_message=opening,
            opening_record_id=records[0].id,
            opening_sequence=1,
            covered_messages=covered,
            tail_message_ids=("m-tail",),
            tail_start_message_id="m-tail",
            tail_start_sequence=4,
            last_covered_message_id="m-tool",
            from_seq=1,
            to_seq=3,
            replaced_record_ids=tuple(r.id for r in records),
            seq_by_record={r.id: r.sequence for r in records},
            archive_records=records,
            position_record_ids={0: records[0].id, 1: records[1].id, 2: records[2].id},
        )

        registry = AlgorithmRegistry.default(budget)
        assert "context-projection-v2" in registry.versions()
        v2, _ = registry.resolve().build(build_input)
        assert v2.algorithm_version == "context-projection-v2"

        registry.register(ProjectionBuilder(budget, algorithm_version="context-projection-v3"))
        v3_algorithm = registry.resolve("context-projection-v3")
        assert v3_algorithm.version == "context-projection-v3"
        v3, _ = v3_algorithm.build(build_input)

        assert v3.algorithm_version == "context-projection-v3"
        assert 'projection_version="context-projection-v3"' in v3.content_text
        assert v3.content_hash != v2.content_hash
        assert v3.projection_id != v2.projection_id
        assert v2.algorithm_version == "context-projection-v2"
        assert 'projection_version="context-projection-v2"' in v2.content_text

        with pytest.raises(UnknownAlgorithmVersionError):
            registry.resolve("context-projection-missing")


class TestProjectionRebuildFromArchive:
    async def test_rebuild_from_archive_matches_realtime_hash_id_and_slots(self) -> None:
        archive = InMemoryArchiveRecorder()
        capture = ArchiveCapture(archive)
        budget = ContextBudget(max_tokens=1800, tool_output_max_chars=12000)
        realtime_repo = InMemoryProjectionRepository()
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.55, tail_fraction=0.20),
            repository=realtime_repo,
            sequence_lookup=RecorderArchiveSequenceLookup(archive),
            trajectory=capture,
            context_budget=budget,
                        content_reader=TrajectoryContentReader(capture),
                        algorithm_registry=AlgorithmRegistry.default(budget),
        )
        session_id = uuid4()
        messages: list[AnyMessage] = [
            HumanMessage(
                content="研发目标：完成溶剂筛选。约束：必须使用水相体系，温度不得超过 65 度。",
                id="u-1",
            ),
            AIMessage(content="确认采用方法 B 作为基准。", id="a-1"),
            ToolMessage(
                content="第 1 组实测：溶解度 42.5 mg/mL，pH 7.2。" + "背景" * 200,
                tool_call_id="tc-1",
                id="t-1",
            ),
            HumanMessage(content="补充约束：只允许在 25 度下测试，不得升温。", id="u-2"),
            AIMessage(content="好的，已记录温度约束。", id="a-2"),
            ToolMessage(
                content="第 2 组实测：收率为 88.4%，杂质 0.12%。" + "备注" * 200,
                tool_call_id="tc-2",
                id="t-2",
            ),
            HumanMessage(
                content="最新进展如何？请结合最新数据继续分析。" * 14,
                id="u-tail",
            ),
        ]
        state = {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-rebuild-eq",
            "request_id": "req-rebuild-eq",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        thread_id = str(session_id)
        view = await compactor.view_for(state, "系统提示：研发助手。", [], thread_id=thread_id)
        assert view is not None and view.compacted_now is True
        realtime = view.projection

        rebuilt_repo = InMemoryProjectionRepository()
        rebuilder = ProjectionRebuilder(
            repository=rebuilt_repo,
            archive=archive,
            registry=AlgorithmRegistry.default(budget),
        )
        result = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=realtime.from_seq,
                to_seq=realtime.to_seq,
            )
        )

        rebuilt = result.projection
        assert rebuilt.content_hash == realtime.content_hash
        assert rebuilt.projection_id == realtime.projection_id
        assert rebuilt.algorithm_version == realtime.algorithm_version
        assert rebuilt.content_text == realtime.content_text
        assert rebuilt.covered_message_ids == realtime.covered_message_ids
        assert rebuilt.replaced_record_ids == realtime.replaced_record_ids
        assert rebuilt.tail_start_message_id == realtime.tail_start_message_id
        assert rebuilt.tail_start_sequence == realtime.tail_start_sequence
        rebuilt_slots = await rebuilt_repo.slots_for(rebuilt.projection_id)
        realtime_slots = await realtime_repo.slots_for(realtime.projection_id)
        assert rebuilt_slots == realtime_slots


class RebuildRunHarness:
    """Runs real-time ContextCompactor against an in-memory canonical archive."""

    def __init__(self, max_tokens: int = 1800) -> None:
        self.archive = InMemoryArchiveRecorder()
        self.capture = ArchiveCapture(self.archive)
        self.budget = ContextBudget(
            max_tokens=max_tokens, tool_output_max_chars=12000
        )
        self.repository = InMemoryProjectionRepository()
        self.compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.55, tail_fraction=0.20),
            repository=self.repository,
            sequence_lookup=RecorderArchiveSequenceLookup(self.archive),
            trajectory=self.capture,
            context_budget=self.budget,
                             content_reader=TrajectoryContentReader(self.capture),
                             algorithm_registry=AlgorithmRegistry.default(self.budget),
        )

    @staticmethod
    def initial_messages() -> list[AnyMessage]:
        return [
            HumanMessage(
                content="研发目标：完成溶剂筛选。必须使用水相体系，温度不得超过 65 度。",
                id="u-1",
            ),
            AIMessage(content="确认采用方法 B 作为基准。", id="a-1"),
            ToolMessage(
                content="第 1 组实测：溶解度 42.5 mg/mL，pH 7.2。" + "背景" * 200,
                tool_call_id="tc-1",
                id="t-1",
            ),
            HumanMessage(content="补充约束：只允许在 25 度下测试，不得升温。", id="u-2"),
            AIMessage(content="好的，已记录温度约束。", id="a-2"),
            ToolMessage(
                content="第 2 组实测：收率为 88.4%，杂质 0.12%。" + "备注" * 200,
                tool_call_id="tc-2",
                id="t-2",
            ),
            HumanMessage(
                content="最新进展如何？请结合最新数据继续分析。" * 14,
                id="u-tail",
            ),
        ]

    def state(
        self,
        session_id: UUID,
        messages: list[AnyMessage],
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> dict[str, Any]:
        return {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-rebuild-harness",
            "request_id": "req-rebuild-harness",
            "actor_kind": actor_kind,
            "actor_id": actor_id,
        }

    async def compact_once(
        self, session_id: UUID, messages: list[AnyMessage], thread_id: str | None = None
    ):
        return await self.compactor.view_for(
            self.state(session_id, messages),
            "系统提示：研发助手。",
            [],
            thread_id=thread_id or str(session_id),
        )


class TestRebuildIdempotencyAndActivation:
    async def test_rebuild_is_idempotent_and_does_not_switch_active_by_default(self) -> None:
        harness = RebuildRunHarness()
        session_id = uuid4()
        thread_id = str(session_id)
        view = await harness.compact_once(session_id, harness.initial_messages())
        assert view is not None and view.compacted_now is True
        realtime = view.projection
        active_before = await harness.repository.get_active(thread_id)
        assert active_before is not None
        archive_count_before = len(await harness.archive.list_records(session_id))

        rebuilder = ProjectionRebuilder(
            repository=harness.repository,
            archive=harness.archive,
            registry=AlgorithmRegistry.default(harness.budget),
        )
        request = RebuildRequest(
            session_id=session_id,
            thread_id=thread_id,
            from_seq=realtime.from_seq,
            to_seq=realtime.to_seq,
            algorithm_version="context-projection-v2",
        )
        first = await rebuilder.rebuild(request)
        second = await rebuilder.rebuild(request)

        assert first.inserted is False
        assert first.activated is False
        assert second.inserted is False
        assert second.activated is False
        assert first.projection.projection_id == realtime.projection_id
        assert second.projection.projection_id == realtime.projection_id
        assert len(await harness.repository.list_projections(thread_id)) == 1
        active_after = await harness.repository.get_active(thread_id)
        assert active_after is not None
        assert active_after.projection_id == active_before.projection_id
        assert len(await harness.archive.list_records(session_id)) == archive_count_before

        switched = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=realtime.from_seq,
                to_seq=realtime.to_seq,
                activate=True,
            )
        )
        assert switched.activated is True
        assert switched.inserted is False

        fresh_repo = InMemoryProjectionRepository()
        isolated = ProjectionRebuilder(
            repository=fresh_repo,
            archive=harness.archive,
            registry=AlgorithmRegistry.default(harness.budget),
        )
        quiet = await isolated.rebuild(request)
        assert quiet.inserted is True
        assert quiet.activated is False
        assert await fresh_repo.get_active(thread_id) is None
        repeat = await isolated.rebuild(request)
        assert repeat.inserted is False
        assert repeat.activated is False
        assert len(await fresh_repo.list_projections(thread_id)) == 1
        assert await fresh_repo.get_active(thread_id) is None


class TestAlgorithmVersionBumpAndRecovery:
    async def test_version_bump_keeps_old_projection_readable_and_recoverable(self) -> None:
        harness = RebuildRunHarness(max_tokens=1800)
        session_id = uuid4()
        thread_id = str(session_id)
        first_messages = harness.initial_messages()
        view = await harness.compact_once(session_id, first_messages)
        assert view is not None and view.compacted_now is True
        old_projection = view.projection
        assert old_projection.algorithm_version == "context-projection-v2"

        v3_registry = AlgorithmRegistry(
            (
                ProjectionBuilder(
                    harness.budget, algorithm_version="context-projection-v2"
                ),
                ProjectionBuilder(
                    harness.budget, algorithm_version="context-projection-v3"
                ),
            ),
            default_version="context-projection-v3",
        )
        relaxed_config = CompactionConfig(trigger_fraction=0.99, tail_fraction=0.05)
        compactor_v3 = ContextCompactor(
            config=relaxed_config,
            repository=harness.repository,
            sequence_lookup=RecorderArchiveSequenceLookup(harness.archive),
            trajectory=ArchiveCapture(harness.archive),
            context_budget=harness.budget,
                           content_reader=TrajectoryContentReader(ArchiveCapture(harness.archive)),
                           algorithm_registry=v3_registry,
        )
        recovered_view = await compactor_v3.view_for(
            harness.state(session_id, first_messages),
            "系统提示：研发助手。",
            [],
            thread_id=thread_id,
        )
        assert recovered_view is not None
        assert recovered_view.compacted_now is False
        assert recovered_view.projection.algorithm_version == "context-projection-v2"
        assert recovered_view.projection.content_text == old_projection.content_text
        assert recovered_view.messages[0].content == old_projection.content_text

        rebuilder = ProjectionRebuilder(
            repository=harness.repository,
            archive=harness.archive,
            registry=v3_registry,
        )
        rebuilt_old = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=old_projection.from_seq,
                to_seq=old_projection.to_seq,
                algorithm_version="context-projection-v2",
            )
        )
        assert rebuilt_old.projection.content_hash == old_projection.content_hash
        assert rebuilt_old.projection.projection_id == old_projection.projection_id

        rebuilt_bumped = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=old_projection.from_seq,
                to_seq=old_projection.to_seq,
                algorithm_version="context-projection-v3",
            )
        )
        bumped_projection = rebuilt_bumped.projection
        assert rebuilt_bumped.activated is False
        assert bumped_projection.algorithm_version == "context-projection-v3"
        assert bumped_projection.content_hash != old_projection.content_hash
        assert 'projection_version="context-projection-v3"' in bumped_projection.content_text
        assert bumped_projection.algorithm_version in {
            p.algorithm_version
            for p in await harness.repository.list_projections(thread_id)
        }

        stored_old = await harness.repository.get_projection(
            old_projection.projection_id
        )
        assert stored_old is not None
        assert stored_old.content_text == old_projection.content_text
        assert stored_old.content_hash == old_projection.content_hash
        assert stored_old.algorithm_version == "context-projection-v2"
        active_after = await harness.repository.get_active(thread_id)
        assert active_after is not None
        assert active_after.projection_id == old_projection.projection_id


class TestProjectionBackfillAndIncrements:
    async def test_backfill_is_repeatable_and_preserves_post_watermark_increments(self) -> None:
        harness = RebuildRunHarness(max_tokens=1600)
        session_id = uuid4()
        thread_id = str(session_id)
        messages = harness.initial_messages()
        view = await harness.compact_once(session_id, messages)
        assert view is not None and view.compacted_now is True
        first_projection = view.projection
        watermark = first_projection.to_seq

        state = harness.state(session_id, messages)
        extra_messages = [
            HumanMessage(content="水位之后的新约束：湿度必须控制在 40% 以内。", id="u-after"),
            AIMessage(content="收到水位后约束，湿度上限 40%。", id="a-after"),
        ]
        for message in extra_messages:
            await harness.capture.append(
                state,
                "user.input" if message.type == "human" else "model.response",
                {"message": message.model_dump(mode="json")},
            )
        records_after_append = await harness.archive.list_records(session_id)
        post_watermark_records = [
            r
            for r in records_after_append
            if r.sequence > watermark and r.kind != "context.compacted"
        ]
        assert len(post_watermark_records) >= 2

        backfill_repo = InMemoryProjectionRepository()
        registry = AlgorithmRegistry(
            (
                ProjectionBuilder(
                    harness.budget, algorithm_version="context-projection-v2"
                ),
                ProjectionBuilder(
                    harness.budget, algorithm_version="context-projection-v3"
                ),
            ),
            default_version="context-projection-v2",
        )
        rebuilder = ProjectionRebuilder(
            repository=backfill_repo,
            archive=harness.archive,
            registry=registry,
        )
        request = BackfillRequest(
            session_id=session_id,
            thread_id=thread_id,
            algorithm_version="context-projection-v3",
        )
        batch1 = await rebuilder.backfill(request)
        batch2 = await rebuilder.backfill(request)

        assert batch1.algorithm_version == "context-projection-v3"
        assert len(batch1.results) == len(batch2.results) >= 1
        for item1, item2 in zip(batch1.results, batch2.results, strict=True):
            assert item1.inserted is True
            assert item1.activated is False
            assert item2.inserted is False
            assert item2.activated is False
            assert item1.projection.projection_id == item2.projection.projection_id
            assert item1.projection.content_hash == item2.projection.content_hash
            assert item1.projection.to_seq <= watermark
            assert item1.projection.algorithm_version == "context-projection-v3"
        assert all(item.inserted is False for item in batch2.results)
        assert await backfill_repo.get_active(thread_id) is None

        after_backfill_records = await harness.archive.list_records(session_id)
        assert [r.id for r in after_backfill_records] == [
            r.id for r in records_after_append
        ]
        for record in post_watermark_records:
            assert record.sequence > watermark

        explicit_start = post_watermark_records[0].sequence
        explicit_end = post_watermark_records[-1].sequence
        v2_window = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=explicit_start,
                to_seq=explicit_end,
                algorithm_version="context-projection-v2",
            )
        )
        covered_ids = set(v2_window.projection.replaced_record_ids)
        assert covered_ids <= {r.id for r in post_watermark_records}
        assert "40%" in v2_window.projection.content_text

        same_version_rebuild = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=first_projection.from_seq,
                to_seq=first_projection.to_seq,
                algorithm_version="context-projection-v2",
            )
        )
        assert (
            same_version_rebuild.projection.content_hash
            == first_projection.content_hash
        )
        assert (
            same_version_rebuild.projection.projection_id
            == first_projection.projection_id
        )


class TestRebuildBoundariesAndErrors:
    async def test_unknown_version_and_empty_range_persist_nothing(self) -> None:
        harness = RebuildRunHarness(max_tokens=1800)
        session_id = uuid4()
        thread_id = str(session_id)
        view = await harness.compact_once(session_id, harness.initial_messages())
        assert view is not None
        rebuilder = ProjectionRebuilder(
            repository=harness.repository,
            archive=harness.archive,
            registry=AlgorithmRegistry.default(harness.budget),
        )

        with pytest.raises(UnknownAlgorithmVersionError):
            await rebuilder.rebuild(
                RebuildRequest(
                    session_id=session_id,
                    thread_id=thread_id,
                    from_seq=view.projection.from_seq,
                    to_seq=view.projection.to_seq,
                    algorithm_version="context-projection-does-not-exist",
                )
            )
        with pytest.raises(UnknownAlgorithmVersionError):
            await rebuilder.backfill(
                BackfillRequest(
                    session_id=session_id,
                    thread_id=thread_id,
                    algorithm_version="context-projection-does-not-exist",
                )
            )
        with pytest.raises(ProjectionRebuildError):
            await rebuilder.rebuild(
                RebuildRequest(
                    session_id=session_id,
                    thread_id=thread_id,
                    from_seq=9000,
                    to_seq=9100,
                )
            )
        assert len(await harness.repository.list_projections(thread_id)) == 1
        with pytest.raises(ValueError):
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=10,
                to_seq=5,
            )
        with pytest.raises(ValueError):
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=0,
                to_seq=5,
            )

    async def test_teammate_scope_rebuilds_only_its_own_actor_records(self) -> None:
        harness = RebuildRunHarness(max_tokens=1800)
        session_id = uuid4()
        main_thread = str(session_id)
        teammate_thread = f"{session_id}:teammate:alpha"

        main_view = await harness.compact_once(
            session_id, harness.initial_messages(), thread_id=main_thread
        )
        assert main_view is not None and main_view.compacted_now is True
        main_active = await harness.repository.get_active(main_thread)
        assert main_active is not None

        tm_actor_id = "teammate:alpha"
        tm_messages: list[AnyMessage] = [
            HumanMessage(
                content="协作者目标：评估涂层附着力，不得使用溶剂 S2，固化时间不得超过 30 分钟。",
                id="tm-u-1",
            ),
            AIMessage(content="协作者确认采用划格法作为判定标准。", id="tm-a-1"),
            ToolMessage(
                content="划格测试等级 1 级，附着力 8.6 MPa，合格率 97.5%。" * 30,
                tool_call_id="tm-tc-1",
                id="tm-t-1",
            ),
            HumanMessage(
                content="协作者补充约束：测试温度必须控制在 23 度。" + "背景" * 150,
                id="tm-u-2",
            ),
            AIMessage(content="协作者最新结论：附着力达标。", id="tm-a-2"),
            HumanMessage(
                content="协作者最新问题：附着力是否达标？" + "背景" * 250,
                id="tm-u-3",
            ),
        ]
        tm_state = harness.state(
            session_id,
            tm_messages,
            actor_kind="teammate",
            actor_id=tm_actor_id,
        )
        tm_state["run_id"] = "run-teammate-alpha"
        tm_capture = ArchiveCapture(harness.archive)
        tm_repo = InMemoryProjectionRepository()
        tm_compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.40, tail_fraction=0.20),
            repository=tm_repo,
            sequence_lookup=RecorderArchiveSequenceLookup(harness.archive),
            trajectory=tm_capture,
            context_budget=harness.budget,
                           content_reader=TrajectoryContentReader(tm_capture),
                           algorithm_registry=AlgorithmRegistry.default(harness.budget),
        )
        tm_view = await tm_compactor.view_for(
            tm_state, "协作者系统提示。", [], thread_id=teammate_thread
        )
        assert tm_view is not None and tm_view.compacted_now is True
        tm_projection = tm_view.projection

        shared_rebuilder = ProjectionRebuilder(
            repository=tm_repo,
            archive=harness.archive,
            registry=AlgorithmRegistry.default(harness.budget),
        )
        rebuilt_tm = await shared_rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=teammate_thread,
                from_seq=tm_projection.from_seq,
                to_seq=tm_projection.to_seq,
                actor_kind="teammate",
                actor_id=tm_actor_id,
            )
        )
        assert rebuilt_tm.projection.content_hash == tm_projection.content_hash
        assert rebuilt_tm.projection.projection_id == tm_projection.projection_id
        assert rebuilt_tm.projection.actor_kind == "teammate"
        assert rebuilt_tm.projection.actor_id == tm_actor_id
        assert "u-1" not in rebuilt_tm.projection.covered_message_ids

        main_still_active = await harness.repository.get_active(main_thread)
        assert main_still_active is not None
        assert main_still_active.projection_id == main_active.projection_id
        assert (
            await tm_repo.get_active(main_thread) is None
        )


class RebuildOrchestratorModel(BaseChatModel):
    seen: list[list[Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "rebuild-orchestrator-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(
        self, messages, stop=None, run_manager=None, **kwargs
    ) -> ChatResult:
        self.seen.append(list(messages))
        index = len(self.seen)
        if index % 2 == 1:
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            id=f"ai-tool-{index}",
                            tool_calls=[
                                {
                                    "name": "measure_batch",
                                    "args": {"batch": f"B-{index}"},
                                    "id": f"call-mb-{index}",
                                }
                            ],
                        )
                    )
                ]
            )
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content=f"第{index}轮阶段结论：收率稳定在 91.2%，温度控制在 58 度。",
                        id=f"ai-final-{index}",
                    )
                )
            ]
        )


class RebuildMeasureTool:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        self.calls.append(args)
        return {
            "batch": args["batch"],
            "yield_pct": 91.2,
            "detail": "批次实测曲线与杂质分布完整记录：" + "参数" * 900,
        }


class TestOrchestratorMultiCompactionRebuild:
    async def test_tool_loop_multi_turn_rebuild_matches_each_realtime_window(self) -> None:
        model = RebuildOrchestratorModel()
        tool = RebuildMeasureTool()
        catalog = ToolCatalog(
            [
                ToolDefinition(
                    name="measure_batch",
                    description="measure batch",
                    args_schema={
                        "type": "object",
                        "properties": {"batch": {"type": "string"}},
                        "required": ["batch"],
                        "additionalProperties": False,
                    },
                    mcp_server="molecule-properties",
                )
            ]
        )
        archive = InMemoryArchiveRecorder()
        budget = ContextBudget(max_tokens=3600, tool_output_max_chars=12000)
        realtime_repo = InMemoryProjectionRepository()
        graph = ReActGraph(
            model,
            tools={"measure_batch": tool},
            catalog=catalog,
            checkpointer=InMemorySaver(),
            context_budget=budget,
            archive=archive,
            compaction_config=CompactionConfig(
                trigger_fraction=0.55, tail_fraction=0.20
            ),
            projection_repository=realtime_repo,
        ).compile()
        orchestrator = RunOrchestrator(graph, NullEventWriter(), archive=archive)
        session_id = uuid4()
        thread_id = str(session_id)
        for turn in range(4):
            await orchestrator.run(
                RuntimeRunRequest(
                    session_id=session_id,
                    tenant_id=uuid4(),
                    user_id=uuid4(),
                    session_kind="research_task",
                    message=RuntimeMessage(
                        id=uuid4(),
                        seq=turn + 1,
                        content=[
                            {
                                "type": "text",
                                "text": f"第{turn + 1}轮：温度不得超过 70 度，评估批次 B-{turn}。",
                            }
                        ],
                    ),
                    request_id=f"req-orch-rebuild-{turn}",
                    role="member",
                    allowed_tools=["measure_batch"],
                ),
                f"run-orch-rebuild-{turn}",
            )

        rows = await realtime_repo.list_projections(thread_id)
        assert rows, "expected real-time compaction projections"
        rebuilt_repo = InMemoryProjectionRepository()
        rebuilder = ProjectionRebuilder(
            repository=rebuilt_repo,
            archive=archive,
            registry=AlgorithmRegistry.default(budget),
        )
        for row in rows:
            rebuilt = await rebuilder.rebuild(
                RebuildRequest(
                    session_id=session_id,
                    thread_id=thread_id,
                    from_seq=row.from_seq,
                    to_seq=row.to_seq,
                    algorithm_version=row.algorithm_version,
                )
            )
            assert rebuilt.projection.content_hash == row.content_hash
            assert rebuilt.projection.projection_id == row.projection_id


class TestRebuildManualFocusCompatibility:
    async def test_manual_focus_keeps_hash_validation_and_backfill_idempotency(self) -> None:
        harness = RebuildRunHarness(max_tokens=2600)
        session_id = uuid4()
        thread_id = str(session_id)
        messages = harness.initial_messages()
        state = harness.state(session_id, messages)
        view = await harness.compactor.view_for(
            state,
            "系统提示：研发助手。",
            [],
            thread_id=thread_id,
            trigger_source="manual",
            focus="优先保留溶解度与温度约束",
        )
        assert view is not None and view.compacted_now is True
        realtime = view.projection
        assert realtime.trigger_source == "manual"
        assert realtime.audit_metadata.get("focus") == "优先保留溶解度与温度约束"

        compacted_records = [
            r
            for r in await harness.archive.list_records(session_id)
            if r.kind == "context.compacted"
        ]
        assert len(compacted_records) == 1
        first_compacted = compacted_records[0]
        assert first_compacted.payload["focus"] == "优先保留溶解度与温度约束"
        second_focus = "只保留杂质与收率数据"
        second_record_id = ProjectionBuilder.compacted_record_id(
            realtime.projection_id, "manual", second_focus
        )
        assert second_record_id != first_compacted.id
        assert (
            ProjectionBuilder.compacted_record_id(
                realtime.projection_id, "manual", realtime.audit_metadata["focus"]
            )
            == first_compacted.id
        )
        appended = await harness.capture.append(
            state,
            "context.compacted",
            {
                **first_compacted.payload,
                "focus": second_focus,
            },
            references=first_compacted.references,
            record_id=second_record_id,
        )
        assert appended is not None

        records_before = await harness.archive.list_records(session_id)
        fresh_repo = InMemoryProjectionRepository()
        rebuilder = ProjectionRebuilder(
            repository=fresh_repo,
            archive=harness.archive,
            registry=AlgorithmRegistry.default(harness.budget),
        )

        bare = await rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=realtime.from_seq,
                to_seq=realtime.to_seq,
            )
        )
        assert bare.inserted is True
        assert bare.activated is False
        assert bare.projection.content_hash == realtime.content_hash
        assert bare.projection.projection_id == realtime.projection_id
        assert bare.projection.content_text == realtime.content_text
        assert await fresh_repo.get_active(thread_id) is None

        batch_first = await rebuilder.backfill(
            BackfillRequest(
                session_id=session_id,
                thread_id=thread_id,
                algorithm_version="context-projection-v2",
            )
        )
        batch_second = await rebuilder.backfill(
            BackfillRequest(
                session_id=session_id,
                thread_id=thread_id,
                algorithm_version="context-projection-v2",
            )
        )
        assert len(batch_first.results) == 1
        assert len(batch_second.results) == 1
        assert batch_first.results[0].projection.projection_id == realtime.projection_id
        assert batch_second.results[0].inserted is False
        assert batch_second.results[0].activated is False
        assert len(await fresh_repo.list_projections(thread_id)) == 1
        assert await fresh_repo.get_active(thread_id) is None

        existing_repo_rebuilder = ProjectionRebuilder(
            repository=harness.repository,
            archive=harness.archive,
            registry=AlgorithmRegistry.default(harness.budget),
        )
        existing_manual = await existing_repo_rebuilder.rebuild(
            RebuildRequest(
                session_id=session_id,
                thread_id=thread_id,
                from_seq=realtime.from_seq,
                to_seq=realtime.to_seq,
                trigger_source="manual",
            )
        )
        assert existing_manual.inserted is False
        assert (
            existing_manual.projection.audit_metadata.get("focus")
            == "优先保留溶解度与温度约束"
        )

        timeline = CanonicalTimeline(records_before)
        rebuilt_slots = await fresh_repo.slots_for(bare.projection.projection_id)
        timeline_messages = [
            entry.message
            for entry in timeline.for_actor(session_id, "main_assistant", "main")
        ]
        validator = ProjectionValidator(
            harness.budget,
            RecorderArchiveSequenceLookup(harness.archive),
            AlgorithmRegistry.default(harness.budget),
        )
        validation = await validator.validate(
            bare.projection,
            rebuilt_slots,
            candidate=realtime,
            messages=timeline_messages,
            tail_messages=[
                m
                for m in timeline_messages
                if m.id == bare.projection.tail_start_message_id
            ],
            system_prompt="系统提示：研发助手。",
            previous_active=None,
        )
        assert validation.ok is True, validation.code
        assert len(await harness.archive.list_records(session_id)) == len(records_before)

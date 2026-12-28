from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import UUID

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage, ToolMessage

from runtime.app.compaction.model import (
    CompactionConfig,
    CompactionScope,
    CompactionView,
    ContextProjection,
    ProjectionBuildInput,
)
from runtime.app.compaction.policy import CompactionPolicy
from runtime.app.compaction.ports import (
    ArchiveSequenceLookup,
    CanonicalContentReader,
    CompactionBudget,
    CompactionTrajectory,
    ProjectionAlgorithm,
)
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    ProjectionRepository,
    TrajectoryContentReader,
)


class ContextCompactor:
    """Auto-compaction use case orchestrating view selection, persistence and audit."""

    def __init__(
        self,
        *,
        config: CompactionConfig,
        repository: ProjectionRepository,
        sequence_lookup: ArchiveSequenceLookup,
        trajectory: CompactionTrajectory,
        context_budget: CompactionBudget,
        content_reader: CanonicalContentReader | None = None,
        algorithm_registry: AlgorithmRegistry | None = None,
    ) -> None:
        self._config = config
        self._repository = repository
        self._sequence_lookup = sequence_lookup
        self._trajectory = trajectory
        self._budget = context_budget
        self._content_reader = content_reader or TrajectoryContentReader(trajectory)
        self._policy = CompactionPolicy(config, context_budget)
        self._builder: ProjectionAlgorithm = (
            algorithm_registry.resolve()
            if algorithm_registry is not None
            else ProjectionBuilder(context_budget)
        )

    async def view_for(
        self,
        state: dict[str, Any],
        system_prompt: str,
        schemas: list[dict[str, Any]],
        *,
        thread_id: str | None = None,
        trigger_source: str = "auto",
    ) -> CompactionView | None:
        session_raw = state.get("session_id")
        messages: list[AnyMessage] = list(state.get("messages") or [])
        if not session_raw or not messages:
            return None
        scope = CompactionScope(
            session_id=UUID(str(session_raw)),
            thread_id=str(thread_id or state.get("thread_id") or session_raw),
            actor_kind=str(state.get("actor_kind") or "main_assistant"),
            actor_id=str(state.get("actor_id") or "main"),
        )
        fitted_system = self._policy.fit_system(system_prompt, schemas)
        active = await self._repository.get_active(scope.thread_id)
        base_index = 0
        current_view_messages: list[AnyMessage] | None = None
        if active is not None:
            offset = active.locate_tail(messages)
            if offset is None:
                active = None
            else:
                base_index = offset
                current_view_messages = [
                    active.to_message(),
                    *self._budget.normalize_tool_outputs(messages[offset:]),
                ]
        probe_messages = (
            current_view_messages if current_view_messages is not None else messages
        )
        context_tokens = self._policy.estimate_prompt_tokens(
            fitted_system, schemas, probe_messages
        )
        if not self._policy.should_trigger(context_tokens):
            if active is not None and current_view_messages is not None:
                return CompactionView(
                    system_prompt=fitted_system,
                    messages=current_view_messages,
                    projection=active,
                    compacted_now=False,
                )
            return None

        selection = self._policy.select_tail(state, min_index=base_index)
        if not self._policy.can_advance(selection.tail_start_index, base_index):
            return self._previous_view(fitted_system, active, current_view_messages)

        built = await self._build_and_archive(
            state=state,
            scope=scope,
            messages=messages,
            tail_messages=selection.tail_messages,
            tail_start_index=selection.tail_start_index,
            fitted_system=fitted_system,
            schemas=schemas,
            trigger_source=trigger_source,
        )
        if built is None:
            return self._previous_view(fitted_system, active, current_view_messages)
        projection, slots, tokens_after = built
        stored = await self._repository.save_candidate(projection, slots)
        persisted = await self._repository.get_projection(stored.projection_id)
        if persisted is None or not self._persisted_matches(persisted, stored):
            return self._previous_view(fitted_system, active, current_view_messages)

        payload = self._compacted_payload(persisted, tokens_after)
        await self._trajectory.append(
            state,
            "context.compacted",
            payload,
            references=persisted.replaced_record_ids,
            record_id=ProjectionBuilder.compacted_record_id(persisted.projection_id),
        )
        await self._repository.activate(scope.thread_id, persisted.projection_id)
        active_now = await self._repository.get_active(scope.thread_id)
        chosen = active_now or persisted
        return self._view_from_projection(
            fitted_system, messages, chosen, compacted_now=True
        )

    async def _build_and_archive(
        self,
        *,
        state: dict[str, Any],
        scope: CompactionScope,
        messages: list[AnyMessage],
        tail_messages: list[AnyMessage],
        tail_start_index: int,
        fitted_system: str,
        schemas: list[dict[str, Any]],
        trigger_source: str,
    ) -> tuple[ContextProjection, tuple, int] | None:
        covered_slice = messages[:tail_start_index]
        covered_non_system = tuple(
            m for m in covered_slice if not isinstance(m, SystemMessage)
        )
        if not covered_non_system:
            return None
        await self._trajectory.ensure_messages(state)
        ref_by_position: dict[int, UUID] = {}
        all_record_ids: list[UUID] = []
        for position, message in enumerate(messages):
            reference = self._trajectory.reference_for_message(state, message)
            if reference is not None:
                ref_by_position[position] = reference
                if reference not in all_record_ids:
                    all_record_ids.append(reference)
        seq_by_record = await self._sequence_lookup.sequences_for(
            scope.session_id,
            all_record_ids,
            actor_kind=scope.actor_kind,
            actor_id=scope.actor_id,
        )
        covered_pairs: list[tuple[int, UUID]] = []
        seen_records: set[UUID] = set()
        for position in range(tail_start_index):
            if isinstance(messages[position], SystemMessage):
                continue
            rid = ref_by_position.get(position)
            if rid is None or rid not in seq_by_record or rid in seen_records:
                continue
            seen_records.add(rid)
            covered_pairs.append((position, rid))
        if not covered_pairs:
            return None
        covered_pairs.sort(key=lambda pair: seq_by_record[pair[1]])
        replaced_record_ids = tuple(rid for _, rid in covered_pairs)
        covered_seqs = [seq_by_record[rid] for rid in replaced_record_ids]
        from_seq = min(covered_seqs)
        to_seq = max(covered_seqs)
        last_covered_id = next(
            (
                str(messages[position].id)
                for position in reversed(range(tail_start_index))
                if not isinstance(messages[position], SystemMessage)
                and messages[position].id is not None
            ),
            None,
        )
        tail_start_sequence = next(
            (
                seq_by_record[ref_by_position[position]]
                for position in range(tail_start_index, len(messages))
                if position in ref_by_position
                and ref_by_position[position] in seq_by_record
            ),
            None,
        )
        opening_pos = next(
            (
                position
                for position, message in enumerate(messages)
                if isinstance(message, HumanMessage)
            ),
            None,
        )
        opening_message = messages[opening_pos] if opening_pos is not None else messages[0]
        opening_record_id = (
            ref_by_position.get(opening_pos)
            if opening_pos is not None
            else ref_by_position.get(0)
        )
        opening_sequence = (
            seq_by_record.get(opening_record_id)
            if opening_record_id is not None
            else None
        )
        tokens_before = self._policy.estimate_prompt_tokens(
            fitted_system, schemas, messages
        )
        position_record_ids: dict[int, UUID] = {}
        non_system_index = 0
        for position in range(tail_start_index):
            if isinstance(messages[position], SystemMessage):
                continue
            ref = ref_by_position.get(position)
            if ref is not None:
                position_record_ids[non_system_index] = ref
            non_system_index += 1
        tool_call_ids = [
            str(m.tool_call_id)
            for m in covered_non_system
            if isinstance(m, ToolMessage) and m.tool_call_id
        ]
        archive_records = tuple(
            await self._content_reader.content_records(
                scope.session_id,
                actor_kind=scope.actor_kind,
                actor_id=scope.actor_id,
                record_ids=replaced_record_ids,
                tool_call_ids=tool_call_ids,
                to_seq=to_seq,
            )
        )
        build_input = ProjectionBuildInput(
            scope=scope,
            opening_message=opening_message,
            opening_record_id=opening_record_id,
            opening_sequence=opening_sequence,
            covered_messages=covered_non_system,
            tail_message_ids=tuple(
                str(m.id) for m in tail_messages if m.id is not None
            ),
            tail_start_message_id=(
                str(tail_messages[0].id)
                if tail_messages and tail_messages[0].id is not None
                else None
            ),
            tail_start_sequence=tail_start_sequence,
            last_covered_message_id=last_covered_id,
            from_seq=from_seq,
            to_seq=to_seq,
            replaced_record_ids=replaced_record_ids,
            seq_by_record=seq_by_record,
            trigger_source=trigger_source,
            archive_records=archive_records,
            position_record_ids=position_record_ids,
        )
        projection, slots = self._builder.build(build_input)
        projection_message = projection.to_message()
        tokens_after = self._policy.estimate_prompt_tokens(
            fitted_system, schemas, [projection_message, *tail_messages]
        )
        projection = replace(
            projection,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
        )
        return projection, slots, tokens_after

    @staticmethod
    def _persisted_matches(
        persisted: ContextProjection, candidate: ContextProjection
    ) -> bool:
        return (
            persisted.content_hash == candidate.content_hash
            and persisted.from_seq == candidate.from_seq
            and persisted.to_seq == candidate.to_seq
            and persisted.algorithm_version == candidate.algorithm_version
        )

    @staticmethod
    def _compacted_payload(
        projection: ContextProjection, tokens_after: int
    ) -> dict[str, Any]:
        return {
            "projection_id": str(projection.projection_id),
            "from_seq": projection.from_seq,
            "to_seq": projection.to_seq,
            "tail_start_sequence": projection.tail_start_sequence,
            "tail_start_message_id": projection.tail_start_message_id,
            "content_hash": projection.content_hash,
            "algorithm_version": projection.algorithm_version,
            "trigger_source": projection.trigger_source,
            "replaced_message_ids": list(projection.covered_message_ids),
            "kept_message_ids": list(projection.kept_message_ids),
            "replaced_record_ids": [
                str(rid) for rid in projection.replaced_record_ids
            ],
            "tokens_before": projection.tokens_before,
            "tokens_after": tokens_after,
            "token_count": projection.token_count,
            "raw_records_retained": True,
            "checkpoint_rewritten": False,
        }

    @staticmethod
    def _previous_view(
        system_prompt: str,
        active: ContextProjection | None,
        current_view_messages: list[AnyMessage] | None,
    ) -> CompactionView | None:
        if active is None or current_view_messages is None:
            return None
        return CompactionView(
            system_prompt=system_prompt,
            messages=current_view_messages,
            projection=active,
            compacted_now=False,
        )

    def _view_from_projection(
        self,
        system_prompt: str,
        messages: list[AnyMessage],
        projection: ContextProjection,
        *,
        compacted_now: bool,
    ) -> CompactionView:
        offset = projection.locate_tail(messages)
        tail_source = messages[offset:] if offset is not None else []
        tail = self._budget.normalize_tool_outputs(tail_source)
        return CompactionView(
            system_prompt=system_prompt,
            messages=[projection.to_message(), *tail],
            projection=projection,
            compacted_now=compacted_now,
        )

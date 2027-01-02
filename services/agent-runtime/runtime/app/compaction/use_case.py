from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from typing import Any
from uuid import UUID

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage, ToolMessage

from runtime.app.compaction.model import (
    CandidateBuildError,
    CompactionAttempt,
    CompactionCircuit,
    CompactionConfig,
    CompactionConfigError,
    CompactionScope,
    CompactionView,
    ContextProjection,
    ProjectionBuildInput,
    ProjectionSlot,
)
from runtime.app.compaction.policy import CompactionPolicy
from runtime.app.compaction.ports import (
    ArchiveSequenceLookup,
    CanonicalContentReader,
    CompactionBudget,
    CompactionSettingsReader,
    CompactionTrajectory,
    ProjectionAlgorithm,
    ProjectionAlgorithmRegistry,
)
from runtime.app.compaction.repository import ProjectionRepository
from runtime.app.compaction.settings import (
    DEFAULT_FRACTION_LABEL,
    DEFAULT_TAIL_FRACTION,
    DEFAULT_TRIGGER_FRACTION,
    UserCompactionSettings,
)
from runtime.app.compaction.validation import ProjectionValidator
from runtime.app.metrics import RuntimeMetrics

logger = logging.getLogger(__name__)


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
        content_reader: CanonicalContentReader,
        algorithm_registry: ProjectionAlgorithmRegistry,
        settings_reader: CompactionSettingsReader | None = None,
    ) -> None:
        self._config = config
        self._repository = repository
        self._sequence_lookup = sequence_lookup
        self._trajectory = trajectory
        self._budget = context_budget
        self._content_reader = content_reader
        self._settings_reader = settings_reader
        self._builder: ProjectionAlgorithm = algorithm_registry.resolve()
        self._circuits: dict[str, CompactionCircuit] = {}
        self._validator = ProjectionValidator(
            context_budget, sequence_lookup, algorithm_registry
        )

    async def view_for(
        self,
        state: dict[str, Any],
        system_prompt: str,
        schemas: list[dict[str, Any]],
        *,
        thread_id: str | None = None,
        trigger_source: str = "auto",
        focus: str | None = None,
        force: bool = False,
    ) -> CompactionView | None:
        started = time.monotonic()
        if trigger_source not in ("auto", "manual"):
            raise ValueError(f"unknown compaction trigger source {trigger_source!r}")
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
        policy = CompactionPolicy(await self._effective_config(state), self._budget)
        fitted_system = policy.fit_system(system_prompt, schemas)
        try:
            active = await self._repository.get_active(scope.thread_id)
        except Exception:
            active = None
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
        context_tokens = policy.estimate_prompt_tokens(
            fitted_system, schemas, probe_messages
        )
        triggered = policy.should_compact(
            trigger_source=trigger_source,
            context_tokens=context_tokens,
            force=force,
        )
        if not triggered:
            if active is not None and current_view_messages is not None:
                if policy.tokens_within_input_budget(context_tokens):
                    return CompactionView(
                        system_prompt=fitted_system,
                        messages=current_view_messages,
                        projection=active,
                        compacted_now=False,
                    )
                return self._previous_view(
                    fitted_system, active, messages, schemas, policy
                )
            return None

        circuit = await self._load_circuit(scope.thread_id)
        current_watermark, current_input_count = (
            await self._input_watermark(state, scope, messages)
            if circuit.circuit_open
            else (0, 0)
        )
        gate = circuit.gate(
            trigger_source=trigger_source,
            watermark=current_watermark,
            input_count=current_input_count,
        )
        if not gate.allowed:
            RuntimeMetrics.record_compaction(
                trigger_source=trigger_source, outcome="circuit_open"
            )
            return self._previous_view(fitted_system, active, messages, schemas, policy)
        circuit = gate.circuit
        if gate.recovered:
            await self._save_circuit(circuit)
        selection = policy.select_tail(state, min_index=base_index)
        if not policy.can_advance(selection.tail_start_index, base_index):
            return self._previous_view(fitted_system, active, messages, schemas, policy)

        attempt = CompactionAttempt(
            state=state,
            scope=scope,
            circuit=circuit,
            active=active,
            messages=messages,
            fitted_system=fitted_system,
            schemas=schemas,
            trigger_source=trigger_source,
            focus=focus,
            started=started,
        )
        try:
            built = await self._build_candidate(
                state=state,
                scope=scope,
                messages=messages,
                tail_messages=selection.tail_messages,
                tail_start_index=selection.tail_start_index,
                fitted_system=fitted_system,
                schemas=schemas,
                trigger_source=trigger_source,
                context_tokens=context_tokens,
                focus=focus,
            )
        except CandidateBuildError as exc:
            return await self._handle_failure(
                attempt,
                policy=policy,
                candidate=None,
                reason_code="projection_build_failed",
                detail=exc.detail,
            )
        except Exception:
            return await self._handle_failure(
                attempt,
                policy=policy,
                candidate=None,
                reason_code="projection_build_failed",
                detail="build_candidate",
            )
        projection, slots = built
        view_messages = [projection.to_message(), *selection.tail_messages]
        compacted_system = self._fit_compaction_system(
            fitted_system, schemas, view_messages
        )
        tokens_after = policy.estimate_prompt_tokens(
            compacted_system, schemas, view_messages
        )
        if not policy.tokens_within_input_budget(tokens_after):
            return self._previous_view(fitted_system, active, messages, schemas, policy)
        projection = replace(projection, tokens_after=tokens_after)

        slots_stored = ()
        try:
            stored = await self._repository.save_candidate(projection, slots)
            persisted = await self._repository.get_projection(stored.projection_id)
            if persisted is not None:
                slots_stored = await self._repository.slots_for(persisted.projection_id)
        except Exception:
            persisted = None
        if persisted is None:
            return await self._handle_failure(
                attempt,
                policy=policy,
                candidate=projection,
                reason_code="projection_persist_failed",
                detail="save_candidate",
            )
        view_messages = [persisted.to_message(), *selection.tail_messages]
        validation = await self._validator.validate(
            persisted,
            slots_stored,
            candidate=projection,
            messages=messages,
            tail_messages=selection.tail_messages,
            system_prompt=compacted_system,
            previous_active=active,
            schemas=schemas,
        )
        if not validation.ok:
            return await self._handle_failure(
                attempt,
                policy=policy,
                candidate=persisted,
                reason_code="projection_validation_failed",
                detail=validation.code,
            )

        try:
            await self._repository.activate(scope.thread_id, persisted.projection_id)
        except Exception:
            return await self._handle_failure(
                attempt,
                policy=policy,
                candidate=persisted,
                reason_code="projection_persist_failed",
                detail="activate",
            )
        await self._save_circuit(circuit.record_success())
        duration_ms = round(max(0.0, (time.monotonic() - attempt.started) * 1000), 3)
        try:
            archived = await self._trajectory.append(
                state,
                "context.compacted",
                self._compacted_payload(
                    persisted, tokens_after, trigger_source, focus, duration_ms
                ),
                references=persisted.replaced_record_ids,
                record_id=ContextProjection.compacted_record_id(
                    persisted.projection_id, trigger_source, focus
                ),
            )
        except Exception:
            archived = None
        if archived is None:
            try:
                await self._repository.restore_previous_active(
                    scope.thread_id, persisted.projection_id, attempt.active
                )
            except Exception:
                logger.warning(
                    "active projection rollback failed for thread %s", scope.thread_id
                )
            return await self._handle_failure(
                attempt,
                policy=policy,
                candidate=persisted,
                reason_code="compacted_archive_failed",
                detail="context.compacted",
            )
        tokens_before = persisted.tokens_before
        ratio = round(tokens_after / tokens_before, 6) if tokens_before else 0.0
        RuntimeMetrics.record_compaction(
            trigger_source=trigger_source,
            outcome="success",
            duration_seconds=duration_ms / 1000.0,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            compression_ratio=ratio,
        )
        return CompactionView(
            system_prompt=compacted_system,
            messages=view_messages,
            projection=persisted,
            compacted_now=True,
        )

    def _fit_compaction_system(
        self,
        fitted_system: str,
        schemas: list[dict[str, Any]],
        view_messages: list[AnyMessage],
    ) -> str:
        body_tokens = sum(
            self._budget.estimate_message(m)
            for m in view_messages
            if not isinstance(m, SystemMessage)
        )
        schema_tokens = self._budget.estimate_text(
            json.dumps(schemas, ensure_ascii=False, default=str)
        )
        limit = self._budget.input_budget_tokens
        overhead = self._budget.message_overhead_tokens
        allowance = limit - schema_tokens - body_tokens - overhead
        return self._budget.fit_system_prompt(fitted_system, allowance)

    async def reset_circuit(self, thread_id: str) -> None:
        """Manually reset a thread's compaction circuit and failure counter."""
        current = await self._load_circuit(thread_id)
        await self._save_circuit(current.recovered())

    async def _effective_config(self, state: dict[str, Any]) -> CompactionConfig:
        """Apply the current user's 压缩阈值 and 保留比例 over deployment defaults."""
        if self._settings_reader is None:
            return self._config
        settings = await self._user_settings(state)
        try:
            return replace(
                self._config,
                trigger_fraction=settings.trigger_fraction,
                tail_fraction=settings.tail_fraction,
            )
        except CompactionConfigError as exc:
            logger.warning(
                "compaction settings for user %s are invalid, falling back to defaults %s: %s",
                state.get("user_id"),
                DEFAULT_FRACTION_LABEL,
                exc,
            )
            return replace(
                self._config,
                trigger_fraction=DEFAULT_TRIGGER_FRACTION,
                tail_fraction=DEFAULT_TAIL_FRACTION,
            )

    async def _user_settings(self, state: dict[str, Any]) -> UserCompactionSettings:
        reader = self._settings_reader
        if reader is None:
            return UserCompactionSettings.default()
        try:
            return await reader.settings_for(
                tenant_id=str(state.get("tenant_id") or ""),
                user_id=str(state.get("user_id") or ""),
                session_id=str(state.get("session_id") or ""),
                request_id=str(state.get("request_id") or state.get("run_id") or ""),
            )
        except Exception as exc:
            logger.warning(
                "compaction settings read failed for user %s, falling back to defaults %s: %s",
                state.get("user_id"),
                DEFAULT_FRACTION_LABEL,
                exc,
            )
            return UserCompactionSettings.default()

    async def _input_watermark(
        self,
        state: dict[str, Any],
        scope: CompactionScope,
        messages: list[AnyMessage],
    ) -> tuple[int, int]:
        input_messages = [
            m for m in messages if isinstance(m, (HumanMessage, ToolMessage))
        ]
        refs = [
            ref
            for m in input_messages
            if (ref := self._trajectory.reference_for_message(state, m)) is not None
        ]
        found: dict[UUID, int] = {}
        if refs:
            try:
                found = await self._sequence_lookup.sequences_for(
                    scope.session_id,
                    list(dict.fromkeys(refs)),
                    actor_kind=scope.actor_kind,
                    actor_id=scope.actor_id,
                )
            except Exception:
                found = {}
        watermark = max(found.values(), default=0)
        return watermark, len(input_messages)

    async def _handle_failure(
        self,
        attempt: CompactionAttempt,
        *,
        policy: CompactionPolicy,
        candidate: ContextProjection | None,
        reason_code: str,
        detail: str,
    ) -> CompactionView | None:
        previous_view = self._previous_view(
            attempt.fitted_system,
            attempt.active,
            attempt.messages,
            attempt.schemas,
            policy,
        )
        fallback_view = (
            "previous_projection" if previous_view is not None else "deterministic_trim"
        )
        active = attempt.active
        input_watermark, input_count = await self._input_watermark(
            attempt.state, attempt.scope, attempt.messages
        )
        watermark = max(
            candidate.to_seq if candidate is not None else 0,
            active.to_seq if active is not None else 0,
            input_watermark,
        )
        updated = attempt.circuit.record_failure(
            reason_code=reason_code,
            watermark=watermark,
            input_count=input_count,
            threshold=self._config.failure_threshold,
        )
        await self._save_circuit(updated)
        tokens_before = policy.estimate_prompt_tokens(
            attempt.fitted_system, attempt.schemas, attempt.messages
        )
        duration_ms = round(max(0.0, (time.monotonic() - attempt.started) * 1000), 3)
        RuntimeMetrics.record_compaction(
            trigger_source=attempt.trigger_source,
            outcome=(
                "fallback_previous"
                if fallback_view == "previous_projection"
                else "fallback_trim"
            ),
            duration_seconds=duration_ms / 1000.0,
            tokens_before=tokens_before,
            reason_code=reason_code,
            circuit_opened=updated.circuit_open and not attempt.circuit.circuit_open,
        )
        payload: dict[str, Any] = {
            "reason_code": reason_code,
            "detail": detail,
            "fallback_view": fallback_view,
            "circuit_open": updated.circuit_open,
            "consecutive_failures": updated.consecutive_failures,
            "failure_threshold": self._config.failure_threshold,
            "thread_id": attempt.scope.thread_id,
            "trigger_source": attempt.trigger_source,
            "focus": attempt.focus,
            "failure_watermark": watermark,
            "tokens_before": tokens_before,
            "duration_ms": duration_ms,
            "sync_p95_target_ms": self._config.sync_p95_target_ms,
            "algorithm_version": (
                candidate.algorithm_version
                if candidate is not None
                else self._builder.version
            ),
            "candidate_projection_id": (
                str(candidate.projection_id) if candidate is not None else None
            ),
            "active_projection_id": (
                str(active.projection_id)
                if active is not None and previous_view is not None
                else None
            ),
            "raw_records_retained": True,
            "checkpoint_rewritten": False,
        }
        try:
            await self._trajectory.append(
                attempt.state,
                "context.compaction.failed",
                payload,
                references=(
                    candidate.replaced_record_ids if candidate is not None else ()
                ),
                record_id=CompactionCircuit.failure_record_id(
                    attempt.scope.thread_id, updated.failure_attempts
                ),
            )
        except Exception:
            logger.warning(
                "context.compaction.failed audit append failed for thread %s",
                attempt.scope.thread_id,
            )
        if previous_view is None:
            return None
        return replace(previous_view, fallback_view=fallback_view)

    async def _load_circuit(self, thread_id: str) -> CompactionCircuit:
        cached = self._circuits.get(thread_id)
        try:
            stored = await self._repository.load_circuit(thread_id)
        except Exception:
            stored = None
        if stored is not None and (
            cached is None or stored.failure_attempts >= cached.failure_attempts
        ):
            return stored
        if cached is not None:
            return cached
        return CompactionCircuit(thread_id=thread_id)

    async def _save_circuit(self, circuit: CompactionCircuit) -> None:
        self._circuits[circuit.thread_id] = circuit
        try:
            await self._repository.save_circuit(circuit)
        except Exception:
            logger.warning(
                "compaction circuit state persist failed for thread %s",
                circuit.thread_id,
            )

    async def _build_candidate(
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
        context_tokens: int,
        focus: str | None = None,
    ) -> tuple[ContextProjection, tuple[ProjectionSlot, ...]]:
        covered_slice = messages[:tail_start_index]
        covered_non_system = tuple(
            m for m in covered_slice if not isinstance(m, SystemMessage)
        )
        if not covered_non_system:
            raise CandidateBuildError("empty_covered_window")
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
            raise CandidateBuildError("covered_records_unresolved")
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
        tokens_before = context_tokens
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
        if focus is not None:
            projection = replace(
                projection,
                audit_metadata={**projection.audit_metadata, "focus": focus},
            )
        return replace(projection, tokens_before=tokens_before), slots

    def _compacted_payload(
        self,
        projection: ContextProjection,
        tokens_after: int,
        trigger_source: str | None = None,
        focus: str | None = None,
        duration_ms: float = 0.0,
    ) -> dict[str, Any]:
        ratio = (
            round(tokens_after / projection.tokens_before, 6)
            if projection.tokens_before
            else 0.0
        )
        return {
            "projection_id": str(projection.projection_id),
            "from_seq": projection.from_seq,
            "to_seq": projection.to_seq,
            "tail_start_sequence": projection.tail_start_sequence,
            "tail_start_message_id": projection.tail_start_message_id,
            "content_hash": projection.content_hash,
            "algorithm_version": projection.algorithm_version,
            "trigger_source": trigger_source or projection.trigger_source,
            "focus": focus,
            "replaced_message_ids": list(projection.covered_message_ids),
            "kept_message_ids": list(projection.kept_message_ids),
            "replaced_record_ids": [
                str(rid) for rid in projection.replaced_record_ids
            ],
            "tokens_before": projection.tokens_before,
            "tokens_after": tokens_after,
            "compression_ratio": ratio,
            "duration_ms": duration_ms,
            "from_fallback": False,
            "sync_p95_target_ms": self._config.sync_p95_target_ms,
            "token_count": projection.token_count,
            "raw_records_retained": True,
            "checkpoint_rewritten": False,
        }

    def _previous_view(
        self,
        system_prompt: str,
        active: ContextProjection | None,
        messages: list[AnyMessage],
        schemas: list[dict[str, Any]],
        policy: CompactionPolicy,
    ) -> CompactionView | None:
        if active is None:
            return None
        offset = active.locate_tail(messages)
        if offset is None:
            return None
        projection_message = active.to_message()
        tail = self._budget.normalize_tool_outputs(messages[offset:])
        view_messages = [projection_message, *tail]
        if policy.within_input_budget(system_prompt, schemas, view_messages):
            return CompactionView(
                system_prompt=system_prompt,
                messages=view_messages,
                projection=active,
                compacted_now=False,
            )
        extra_tokens = (
            self._budget.estimate_text(
                json.dumps(schemas, ensure_ascii=False, default=str)
            )
            + self._budget.estimate_message(projection_message)
        )
        fitted = self._budget.fit(system_prompt, tail, extra_tokens=extra_tokens)
        fitted_messages = [projection_message, *fitted.messages]
        if not policy.within_input_budget(
            fitted.system_prompt, schemas, fitted_messages
        ):
            return None
        return CompactionView(
            system_prompt=fitted.system_prompt,
            messages=fitted_messages,
            projection=active,
            compacted_now=False,
        )

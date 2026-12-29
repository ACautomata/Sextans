from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from langchain_core.messages import AnyMessage

from runtime.app.compaction.model import (
    ContextProjection,
    ProjectionSlot,
    UnknownAlgorithmVersionError,
)
from runtime.app.compaction.ports import (
    ArchiveSequenceLookup,
    CompactionBudget,
    ProjectionAlgorithm,
    ProjectionAlgorithmRegistry,
)


@dataclass(frozen=True)
class ProjectionValidation:
    """Outcome and machine-readable failure detail of projection validation."""

    ok: bool
    code: str


class ProjectionValidator:
    """Validates persisted projections before they may become model-visible."""

    def __init__(
        self,
        budget: CompactionBudget,
        sequence_lookup: ArchiveSequenceLookup,
        algorithm_registry: ProjectionAlgorithmRegistry,
    ) -> None:
        self._budget = budget
        self._sequence_lookup = sequence_lookup
        self._algorithms = algorithm_registry

    async def validate(
        self,
        persisted: ContextProjection,
        slots: Sequence[ProjectionSlot],
        *,
        candidate: ContextProjection,
        messages: Sequence[AnyMessage],
        tail_messages: Sequence[AnyMessage],
        system_prompt: str,
        previous_active: ContextProjection | None,
    ) -> ProjectionValidation:
        try:
            algorithm = self._algorithms.resolve(persisted.algorithm_version)
        except UnknownAlgorithmVersionError:
            return ProjectionValidation(False, "unknown_algorithm_version")
        if not slots or not self._hash_matches(algorithm, persisted, slots):
            return ProjectionValidation(False, "hash_mismatch")
        if not self._content_matches(algorithm, persisted, slots):
            return ProjectionValidation(False, "content_mismatch")
        if not set(candidate.covered_message_ids) <= set(persisted.covered_message_ids):
            return ProjectionValidation(False, "persisted_mismatch")

        watermark = self._watermark_check(persisted, messages, previous_active)
        if watermark is not None:
            return watermark

        reference_code = await self._reference_check(persisted, slots)
        if reference_code is not None:
            return reference_code

        limit = self._budget.input_budget_tokens
        view_body_tokens = (
            self._budget.message_overhead_tokens
            + self._budget.estimate_text(system_prompt)
            + sum(
                self._budget.estimate_message(m) for m in (persisted.to_message(), *tail_messages)
            )
        )
        if view_body_tokens > limit or persisted.token_count > limit:
            return ProjectionValidation(False, "token_limit_exceeded")

        if (
            persisted.projection_id != candidate.projection_id
            or persisted.thread_id != candidate.thread_id
            or persisted.session_id != candidate.session_id
            or persisted.algorithm_version != candidate.algorithm_version
            or tuple(persisted.replaced_record_ids) != tuple(candidate.replaced_record_ids)
        ):
            return ProjectionValidation(False, "persisted_mismatch")
        return ProjectionValidation(True, "ok")

    @staticmethod
    def _hash_matches(
        algorithm: ProjectionAlgorithm,
        persisted: ContextProjection,
        slots: Sequence[ProjectionSlot],
    ) -> bool:
        recomputed = algorithm.content_hash_for(
            algorithm_version=persisted.algorithm_version,
            session_id=persisted.session_id,
            thread_id=persisted.thread_id,
            from_seq=persisted.from_seq,
            to_seq=persisted.to_seq,
            tail_start_message_id=persisted.tail_start_message_id,
            covered_message_ids=persisted.covered_message_ids,
            head_opening=persisted.head_opening,
            slots=slots,
        )
        if recomputed != persisted.content_hash:
            return False
        return any(
            slot.slot_key == "head_opening" and slot.body == persisted.head_opening
            for slot in slots
        )

    @staticmethod
    def _content_matches(
        algorithm: ProjectionAlgorithm,
        persisted: ContextProjection,
        slots: Sequence[ProjectionSlot],
    ) -> bool:
        head_slot = next((s for s in slots if s.slot_key == "head_opening"), None)
        if head_slot is None:
            return False
        opening_record_id = head_slot.record_ids[0] if head_slot.record_ids else None
        ledger_slot = next((s for s in slots if s.slot_key == "constraint_ledger"), None)
        evidence_slot = next((s for s in slots if s.slot_key == "evidence"), None)
        expected = algorithm.render_text_for(
            content_hash=persisted.content_hash,
            algorithm_version=persisted.algorithm_version,
            from_seq=persisted.from_seq,
            to_seq=persisted.to_seq,
            tail_start_sequence=persisted.tail_start_sequence,
            tail_start_message_id=persisted.tail_start_message_id,
            covered_count=len(persisted.covered_message_ids),
            head_opening=persisted.head_opening,
            opening_record_id=opening_record_id,
            opening_sequence=(head_slot.from_seq if opening_record_id is not None else None),
            ledger_body=ledger_slot.body if ledger_slot is not None else "",
            evidence_body=(evidence_slot.body if evidence_slot is not None else ""),
        )
        return persisted.content_text == expected

    @staticmethod
    def _watermark_check(
        persisted: ContextProjection,
        messages: Sequence[AnyMessage],
        previous_active: ContextProjection | None,
    ) -> ProjectionValidation | None:
        if not (1 <= persisted.from_seq <= persisted.to_seq):
            return ProjectionValidation(False, "watermark_invalid")
        if not persisted.covered_message_ids or not persisted.replaced_record_ids:
            return ProjectionValidation(False, "watermark_invalid")
        if persisted.locate_tail(messages) is None:
            return ProjectionValidation(False, "watermark_invalid")
        if previous_active is not None and persisted.to_seq < previous_active.to_seq:
            return ProjectionValidation(False, "watermark_invalid")
        return None

    async def _reference_check(
        self,
        persisted: ContextProjection,
        slots: Sequence[ProjectionSlot],
    ) -> ProjectionValidation | None:
        replaced = list(dict.fromkeys(persisted.replaced_record_ids))
        slot_refs = [rid for slot in slots for rid in slot.record_ids]
        wanted = list(dict.fromkeys((*replaced, *slot_refs)))
        try:
            found = await self._sequence_lookup.sequences_for(
                persisted.session_id,
                wanted,
                actor_kind=persisted.actor_kind,
                actor_id=persisted.actor_id,
            )
        except Exception:
            return ProjectionValidation(False, "reference_lookup_failed")
        for rid in wanted:
            if rid not in found:
                return ProjectionValidation(False, "reference_missing")
        for rid in replaced:
            seq = found[rid]
            if not (persisted.from_seq <= seq <= persisted.to_seq):
                return ProjectionValidation(False, "watermark_invalid")
        return None

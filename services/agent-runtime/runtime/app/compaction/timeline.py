from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    ToolMessage,
)

from runtime.app.archive.model import ArchiveRecord
from runtime.app.compaction.model import (
    BackfillRequest,
    CanonicalRecordFilter,
    CompactionScope,
    ProjectionBuildInput,
    ProjectionRebuildError,
    RebuildRequest,
)


@dataclass(frozen=True)
class CanonicalMessageEntry:
    """One canonical archive record bound to a checkpoint message identity."""

    record: ArchiveRecord
    message: AnyMessage
    binding_key: tuple[str, str]


class CanonicalTimeline:
    """Reconstructs canonical message bindings in archive sequence order."""

    def __init__(self, records: Sequence[ArchiveRecord]) -> None:
        self._records = tuple(
            sorted(records, key=lambda item: (item.sequence, str(item.id)))
        )
        self._filter = CanonicalRecordFilter()
        self._checkpoint_ids = self._collect_checkpoint_ids()
        self._entries = tuple(self._collect_entries())

    def for_actor(
        self, session_id: UUID, actor_kind: str, actor_id: str
    ) -> tuple[CanonicalMessageEntry, ...]:
        return tuple(
            entry
            for entry in self._entries
            if entry.record.actor.session_id == str(session_id)
            and entry.record.actor.kind == actor_kind
            and entry.record.actor.id == actor_id
        )

    def window_requests(
        self, request: BackfillRequest, algorithm_version: str
    ) -> tuple[RebuildRequest, ...]:
        if request.ranges:
            return tuple(
                RebuildRequest(
                    session_id=request.session_id,
                    thread_id=request.thread_id,
                    from_seq=start,
                    to_seq=end,
                    actor_kind=request.actor_kind,
                    actor_id=request.actor_id,
                    algorithm_version=algorithm_version,
                    activate=request.activate,
                )
                for start, end in sorted(set(request.ranges))
            )

        discovered: dict[tuple[int, int], RebuildRequest] = {}
        for record in self._records:
            if record.kind != "context.compacted":
                continue
            if record.actor.session_id != str(request.session_id):
                continue
            if record.actor.kind != request.actor_kind or record.actor.id != request.actor_id:
                continue
            payload = record.payload
            if not isinstance(payload, dict):
                continue
            start = payload.get("from_seq")
            end = payload.get("to_seq")
            if (
                not isinstance(start, int)
                or not isinstance(end, int)
                or isinstance(start, bool)
                or isinstance(end, bool)
                or start < 1
                or end < start
            ):
                continue
            key = (start, end)
            if key in discovered:
                continue
            trigger = payload.get("trigger_source")
            kept = payload.get("kept_message_ids")
            tail_id = payload.get("tail_start_message_id")
            tail_seq = payload.get("tail_start_sequence")
            discovered[key] = RebuildRequest(
                session_id=request.session_id,
                thread_id=request.thread_id,
                from_seq=start,
                to_seq=end,
                actor_kind=request.actor_kind,
                actor_id=request.actor_id,
                algorithm_version=algorithm_version,
                activate=request.activate,
                tail_start_message_id=str(tail_id) if tail_id is not None else None,
                tail_start_sequence=(
                    int(tail_seq)
                    if isinstance(tail_seq, int) and not isinstance(tail_seq, bool)
                    else None
                ),
                kept_message_ids=(
                    tuple(str(item) for item in kept)
                    if isinstance(kept, list)
                    else ()
                ),
                trigger_source=trigger if trigger in ("auto", "manual") else "auto",
            )
        return tuple(discovered[key] for key in sorted(discovered))

    def build_input(self, request: RebuildRequest) -> ProjectionBuildInput:
        entries = self.for_actor(
            request.session_id, request.actor_kind, request.actor_id
        )
        covered: list[CanonicalMessageEntry] = []
        covered_keys: set[tuple[str, str]] = set()
        for entry in entries:
            if entry.binding_key in covered_keys:
                continue
            if request.from_seq <= entry.record.sequence <= request.to_seq:
                covered_keys.add(entry.binding_key)
                covered.append(entry)
        if not covered:
            raise ProjectionRebuildError(
                f"no canonical message records for thread {request.thread_id!r} "
                f"in archive range {request.from_seq}..{request.to_seq}"
            )

        covered_messages = tuple(
            self._with_checkpoint_id(entry) for entry in covered
        )
        position_record_ids = {
            index: entry.record.id for index, entry in enumerate(covered)
        }
        replaced_record_ids = tuple(entry.record.id for entry in covered)
        replaced_set = set(replaced_record_ids)
        seq_by_record = {entry.record.id: entry.record.sequence for entry in entries}
        from_seq = covered[0].record.sequence
        to_seq = covered[-1].record.sequence

        tail_entries = [
            entry
            for entry in entries
            if entry.record.sequence > to_seq
            and entry.binding_key not in covered_keys
        ]
        tail_message_ids = request.kept_message_ids or tuple(
            dict.fromkeys(
                str(entry.message.id)
                for entry in tail_entries
                if entry.message.id is not None
            )
        )
        tail_start_message_id = request.tail_start_message_id
        tail_start_sequence = request.tail_start_sequence
        if tail_start_message_id is None:
            if tail_entries and tail_entries[0].message.id is not None:
                tail_start_message_id = str(tail_entries[0].message.id)
            if tail_start_sequence is None and tail_entries:
                tail_start_sequence = tail_entries[0].record.sequence
        elif tail_start_sequence is None:
            tail_start_sequence = next(
                (
                    entry.record.sequence
                    for entry in tail_entries
                    if entry.message.id == tail_start_message_id
                ),
                None,
            )

        opening_index = next(
            (
                index
                for index, message in enumerate(covered_messages)
                if isinstance(message, HumanMessage)
            ),
            0,
        )
        opening_message = covered_messages[opening_index]
        opening_record_id = position_record_ids.get(opening_index)
        opening_sequence = (
            seq_by_record.get(opening_record_id)
            if opening_record_id is not None
            else None
        )
        last_covered_message_id = (
            str(covered_messages[-1].id)
            if covered_messages and covered_messages[-1].id is not None
            else None
        )
        tool_call_ids = {
            str(message.tool_call_id)
            for message in covered_messages
            if isinstance(message, ToolMessage) and message.tool_call_id
        }
        archive_records = self._source_records(
            request, replaced_set, tool_call_ids, to_seq
        )
        return ProjectionBuildInput(
            scope=CompactionScope(
                session_id=request.session_id,
                thread_id=request.thread_id,
                actor_kind=request.actor_kind,
                actor_id=request.actor_id,
            ),
            opening_message=opening_message,
            opening_record_id=opening_record_id,
            opening_sequence=opening_sequence,
            covered_messages=covered_messages,
            tail_message_ids=tuple(tail_message_ids),
            tail_start_message_id=tail_start_message_id,
            tail_start_sequence=tail_start_sequence,
            last_covered_message_id=last_covered_message_id,
            from_seq=from_seq,
            to_seq=to_seq,
            replaced_record_ids=replaced_record_ids,
            seq_by_record=seq_by_record,
            trigger_source=request.trigger_source,
            archive_records=archive_records,
            position_record_ids=position_record_ids,
        )

    def _source_records(
        self,
        request: RebuildRequest,
        replaced_set: set[UUID],
        tool_call_ids: set[str],
        to_seq: int,
    ) -> tuple[ArchiveRecord, ...]:
        selected: dict[UUID, ArchiveRecord] = {}
        for record in self._records:
            if record.id not in replaced_set:
                continue
            if self._filter.is_content_record(
                record, request.actor_kind, request.actor_id
            ):
                selected[record.id] = record
        for record in self._records:
            if record.id in selected:
                continue
            if record.actor.session_id != str(request.session_id):
                continue
            if not self._filter.is_content_record(
                record, request.actor_kind, request.actor_id
            ):
                continue
            call_id = self._filter.tool_call_id(record)
            if (
                record.kind == "tool.result"
                and call_id is not None
                and call_id in tool_call_ids
                and record.sequence <= to_seq
            ):
                selected[record.id] = record
        return tuple(
            selected[key]
            for key in sorted(
                selected, key=lambda rid: (selected[rid].sequence, str(rid))
            )
        )

    def _with_checkpoint_id(
        self, entry: CanonicalMessageEntry
    ) -> AnyMessage:
        checkpoint_id = self._checkpoint_ids.get(entry.binding_key)
        if checkpoint_id is not None and entry.message.id != checkpoint_id:
            return entry.message.model_copy(update={"id": checkpoint_id})
        return entry.message

    def _collect_checkpoint_ids(self) -> dict[tuple[str, str], str]:
        ids: dict[tuple[str, str], str] = {}
        for record in self._records:
            if record.kind not in CanonicalRecordFilter.CONTENT_KINDS:
                continue
            if record.kind == "model.request":
                continue
            payload = record.payload
            if (
                not isinstance(payload, dict)
                or set(payload.keys()) != {"message"}
            ):
                continue
            raw = payload["message"]
            if not isinstance(raw, dict):
                continue
            if raw.get("type") == "tool" and raw.get("tool_call_id"):
                key = ("tool", str(raw["tool_call_id"]))
                message_id = raw.get("id")
            elif raw.get("type") in ("human", "ai", "tool") and raw.get("id"):
                key = ("message", str(raw["id"]))
                message_id = raw["id"]
            else:
                continue
            if message_id is not None:
                ids.setdefault(key, str(message_id))
        return ids

    def _collect_entries(self) -> list[CanonicalMessageEntry]:
        collected: list[CanonicalMessageEntry] = []
        for record in self._records:
            message = self._message_for(record)
            if message is None:
                continue
            if isinstance(message, ToolMessage) and message.tool_call_id:
                binding_key = ("tool", str(message.tool_call_id))
            elif message.id is not None:
                binding_key = ("message", str(message.id))
            else:
                continue
            collected.append(
                CanonicalMessageEntry(
                    record=record,
                    message=message,
                    binding_key=binding_key,
                )
            )
        return collected

    @staticmethod
    def _message_for(record: ArchiveRecord) -> AnyMessage | None:
        if record.kind not in CanonicalRecordFilter.CONTENT_KINDS:
            return None
        if record.kind == "model.request":
            return None
        payload = record.payload
        if not isinstance(payload, dict):
            return None
        raw: dict | None = None
        nested = payload.get("message")
        if isinstance(nested, dict) and nested.get("type") in (
            "human",
            "ai",
            "tool",
        ):
            raw = nested
        elif record.kind == "model.response" and payload.get("type") == "ai":
            raw = payload
        if raw is None:
            return None
        kind = raw["type"]
        if kind == "human":
            return HumanMessage(**raw)
        if kind == "ai":
            return AIMessage(**raw)
        return ToolMessage(**raw)

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import UUID

from sextans.common.search import CjkBigramTokenizer
from sextans.contracts import ActorKind
from sextans.contracts.memory import (
    ArchiveReadInput,
    ArchiveReadOutput,
    ArchiveRecordHit,
    ArchiveSearchInput,
    ArchiveSearchOutput,
    ArchiveWindowInput,
    ArchiveWindowOutput,
)

from memory.application.hotnote.model import ActorIdentity, TaskAccess
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexForbidden


@dataclass(frozen=True)
class ArchiveRecordCandidate:
    record_id: UUID
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    sequence: int
    kind: str
    actor_kind: str
    actor_id: str
    role: str
    content: str
    sha256: str


@dataclass(frozen=True)
class ActorRecordFilter:
    runtime_actors_only: bool
    actor_kind: str | None
    actor_id: str | None


class ArchiveScopePolicy:
    """Enforces task, role, session, actor and canonical-kind rules for archive reads."""

    def __init__(self, authorization: MemoryAuthorization) -> None:
        self._authorization = authorization

    def authorize_request(
        self,
        identity: ActorIdentity,
        task: TaskAccess,
        session_id: UUID,
        tool_name: str,
    ) -> None:
        if session_id != identity.session_id:
            raise MemoryIndexForbidden("archive session scope must match bound session")
        self._authorization.read_scope(identity, task)
        task.authorize(identity, write=False)
        if identity.is_teammate and (
            identity.allowed_tools is None or tool_name not in identity.allowed_tools
        ):
            raise MemoryIndexForbidden("archive tool is not assigned to this teammate")

    def record_filter(self, identity: ActorIdentity) -> ActorRecordFilter:
        if identity.is_main_actor:
            return ActorRecordFilter(
                runtime_actors_only=True, actor_kind=None, actor_id=None
            )
        if (
            identity.is_teammate
            and identity.teammate_id is not None
            and identity.actor_id
            == ActorKind.teammate_actor_id(identity.teammate_id)
        ):
            return ActorRecordFilter(
                runtime_actors_only=False,
                actor_kind="teammate",
                actor_id=identity.actor_id,
            )
        raise MemoryIndexForbidden("actor is not an authorized runtime actor")

    def authorize_record(
        self,
        identity: ActorIdentity,
        task: TaskAccess,
        record: ArchiveRecordCandidate,
    ) -> None:
        if (
            record.tenant_id != task.tenant_id
            or record.session_id != task.session_id
            or record.user_id != task.owner_id
        ):
            raise MemoryIndexForbidden("record is outside the authorized task scope")
        if record.kind == "model.request":
            raise MemoryIndexForbidden(
                "model.request snapshots are excluded from canonical archive"
            )
        scope = self.record_filter(identity)
        if not self.matches_actor(scope, record):
            raise MemoryIndexForbidden("record is outside the actor scope")

    def matches_actor(
        self, scope: ActorRecordFilter, record: ArchiveRecordCandidate
    ) -> bool:
        if scope.runtime_actors_only:
            return ActorKind.is_runtime_actor(record.actor_kind) and bool(record.actor_id)
        return (
            record.actor_kind == scope.actor_kind
            and record.actor_id == scope.actor_id
        )

    def verify_integrity(self, record: ArchiveRecordCandidate) -> None:
        digest = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
        if digest != record.sha256:
            raise MemoryIndexForbidden("raw archive content hash does not match")


class ArchiveResultProjector:
    """Builds bounded untrusted snippets and row/byte budgets from candidates."""

    def __init__(self, tokenizer: CjkBigramTokenizer) -> None:
        self._tokenizer = tokenizer

    def search(
        self, rows: list[ArchiveRecordCandidate], request: ArchiveSearchInput
    ) -> ArchiveSearchOutput:
        hits = [
            self._snippet_hit(row, request.query, request.snippet_chars)
            for row in rows
        ]
        kept, size = self._budget(hits, request.row_limit, request.byte_limit)
        return ArchiveSearchOutput(
            session_id=request.session_id,
            results=kept,
            row_count=len(kept),
            bytes_returned=size,
            truncated=len(kept) < len(rows) or any(hit.truncated for hit in kept),
        )

    def window(
        self, rows: list[ArchiveRecordCandidate], request: ArchiveWindowInput
    ) -> ArchiveWindowOutput:
        hits = [self._snippet_hit(row, "", request.snippet_chars) for row in rows]
        kept, size = self._budget(hits, request.row_limit, request.byte_limit)
        return ArchiveWindowOutput(
            session_id=request.session_id,
            results=kept,
            row_count=len(kept),
            bytes_returned=size,
            truncated=len(kept) < len(rows) or any(hit.truncated for hit in kept),
        )

    def read(
        self, record: ArchiveRecordCandidate, request: ArchiveReadInput
    ) -> ArchiveReadOutput:
        hit = self._full_hit(record, request.byte_limit)
        size = len(hit.snippet.encode("utf-8"))
        return ArchiveReadOutput(
            session_id=request.session_id,
            record=hit,
            row_count=1,
            bytes_returned=size,
            truncated=hit.truncated,
        )

    def _snippet_hit(
        self, record: ArchiveRecordCandidate, query: str, snippet_chars: int
    ) -> ArchiveRecordHit:
        snippet, clipped = self._tokenizer.snippet(
            record.content, query, snippet_chars
        )
        return ArchiveRecordHit(
            record_id=record.record_id,
            sequence=record.sequence,
            kind=record.kind,
            snippet=snippet,
            truncated=clipped,
        )

    def _full_hit(
        self, record: ArchiveRecordCandidate, byte_limit: int
    ) -> ArchiveRecordHit:
        overhead = len(record.kind.encode("utf-8")) + 400
        budget = max(0, byte_limit - overhead)
        raw = record.content.encode("utf-8")
        if len(raw) <= budget:
            text, clipped = record.content, False
        else:
            text = raw[:budget].decode("utf-8", errors="ignore")
            clipped = True
        return ArchiveRecordHit(
            record_id=record.record_id,
            sequence=record.sequence,
            kind=record.kind,
            snippet=text,
            truncated=clipped,
        )

    @staticmethod
    def _budget(
        hits: list[ArchiveRecordHit], row_limit: int, byte_limit: int
    ) -> tuple[list[ArchiveRecordHit], int]:
        kept: list[ArchiveRecordHit] = []
        size = 0
        for hit in hits:
            item_bytes = len(hit.snippet.encode("utf-8"))
            if len(kept) >= row_limit or size + item_bytes > byte_limit:
                break
            kept.append(hit)
            size += item_bytes
        return kept, size

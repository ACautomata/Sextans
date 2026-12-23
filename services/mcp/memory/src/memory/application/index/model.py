from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sextans_common import Uuid7
from sextans_contracts.memory import (
    DeclarativeMemoryEvent,
    MemoryIndexReference,
    MemoryIndexRevision,
)


class MemoryIndexError(Exception):
    pass


class MemoryIndexNotFound(MemoryIndexError):
    pass


class MemoryIndexForbidden(MemoryIndexError):
    pass


class MemoryIndexConflict(MemoryIndexError):
    pass


@dataclass(frozen=True)
class RawRecordReference:
    id: UUID
    tenant_id: UUID
    session_id: UUID
    user_id: UUID
    actor_id: str
    kind: str
    sequence: int
    sha256: str
    role: str
    complete: bool
    actor_kind: str

    def authorize(self, identity, session_id: UUID, owner_id: UUID) -> None:
        if self.tenant_id != identity.tenant_id or self.session_id != session_id:
            raise MemoryIndexForbidden("record is outside the research task")
        if not self.complete:
            raise MemoryIndexConflict("raw record is not complete")
        if self.kind.startswith("tool_call") and not self.kind.endswith(".completed"):
            raise MemoryIndexConflict("tool call must be completed")
        if identity.role != "admin" and self.actor_id != identity.actor_id:
            raise MemoryIndexForbidden("record is outside the actor scope")

    def reference(self) -> MemoryIndexReference:
        return MemoryIndexReference(
            record_id=self.id,
            kind=self.kind,
            sequence=self.sequence,
            sha256=self.sha256,
            role=self.role,
        )


@dataclass(frozen=True)
class MemoryIndexDraft:
    reason: str
    summary: str
    tags: tuple[str, ...]
    record_refs: tuple[MemoryIndexReference, ...]
    content_sha256: str

    @classmethod
    def create(
        cls, reason: str, summary: str, tags: list[str], refs: tuple[MemoryIndexReference, ...]
    ) -> MemoryIndexDraft:
        clean_tags = tuple(dict.fromkeys(tag.strip() for tag in tags if tag.strip()))
        if any(len(tag) > 100 for tag in clean_tags):
            raise ValueError("memory index tag is too long")
        content = {
            "reason": reason,
            "summary": summary,
            "tags": clean_tags,
            "record_refs": [ref.model_dump(mode="json") for ref in refs],
        }
        canonical = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return cls(
            reason, summary, clean_tags, refs, hashlib.sha256(canonical.encode()).hexdigest()
        )


class MemoryIndexAggregate:
    def __init__(self, current: MemoryIndexRevision | None = None) -> None:
        self._current = current

    def append(
        self,
        *,
        identity,
        session_id: UUID,
        index_id: UUID | None,
        idempotency_key: str,
        draft: MemoryIndexDraft,
        now: datetime,
    ) -> tuple[MemoryIndexRevision, DeclarativeMemoryEvent]:
        if self._current and index_id != self._current.index_id:
            raise MemoryIndexNotFound(str(index_id))
        version = self._current.version + 1 if self._current else 1
        if self._current and draft.content_sha256 == self._current.content_sha256:
            raise MemoryIndexConflict("revision must change the index")
        revision = MemoryIndexRevision(
            index_id=index_id or Uuid7.new(),
            tenant_id=identity.tenant_id,
            session_id=session_id,
            version=version,
            idempotency_key=idempotency_key,
            reason=draft.reason,
            summary=draft.summary,
            tags=list(draft.tags),
            record_refs=list(draft.record_refs),
            content_sha256=draft.content_sha256,
            user_id=identity.user_id,
            actor_id=identity.actor_id,
            actor_kind=identity.actor_kind,
            actor_role=identity.role,
            created_at=now,
        )
        event = DeclarativeMemoryEvent(
            type="memory.index.created" if version == 1 else "memory.index.revised",
            event_id=Uuid7.new(),
            session_id=session_id,
            version=version,
            revision_id=revision.index_id,
            content_sha256=revision.content_sha256,
            actor_id=identity.user_id,
            actor_role=identity.role,
            created_at=now,
            actor_kind=identity.actor_kind,
            memory_actor_id=identity.actor_id,
            data={"index_id": str(revision.index_id), "provenance": "agent_summary"},
        )
        return revision, event

    @staticmethod
    def idempotent(existing: MemoryIndexRevision, draft: MemoryIndexDraft) -> Any:
        if existing.content_sha256 != draft.content_sha256:
            raise MemoryIndexConflict("idempotency key has different content")
        return existing

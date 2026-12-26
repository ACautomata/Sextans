from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sextans_common import Uuid7
from sextans_contracts import ActorKind
from sextans_contracts.memory import (
    DeclarativeMemoryEvent,
    HotNoteContent,
    HotNoteRevision,
)


class HotNoteError(Exception):
    pass


class HotNoteNotFound(HotNoteError):
    pass


class HotNoteForbidden(HotNoteError):
    pass


class HotNoteReadOnly(HotNoteError):
    pass


class HotNoteConflict(HotNoteError):
    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"expected version {expected_version}, current version is {actual_version}"
        )


@dataclass(frozen=True)
class ActorIdentity:
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    role: str
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    allowed_tools: frozenset[str] | None = None
    teammate_id: UUID | None = None

    @property
    def is_main_actor(self) -> bool:
        return ActorKind.is_main_assistant(self.actor_kind) and self.actor_id == "main"

    @property
    def is_teammate(self) -> bool:
        return ActorKind.is_teammate(self.actor_kind)


@dataclass(frozen=True)
class TaskAccess:
    tenant_id: UUID
    session_id: UUID
    owner_id: UUID
    can_read: bool
    can_write: bool
    writable: bool

    def authorize(self, identity: ActorIdentity, *, write: bool) -> None:
        if identity.tenant_id != self.tenant_id:
            raise HotNoteNotFound(str(self.session_id))
        permitted = self.can_write if write else self.can_read
        if not permitted or (write and not self.writable):
            raise HotNoteForbidden(str(self.session_id))


class HotNoteAggregate:
    """Owns content hashing, revision identities and optimistic-version rules."""

    def __init__(self, current: HotNoteRevision | None = None) -> None:
        self._current = current

    @property
    def version(self) -> int:
        return self._current.version if self._current else 0

    def revise(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        author_id: UUID,
        expected_version: int,
        content: HotNoteContent,
        now: datetime,
    ) -> tuple[HotNoteRevision, DeclarativeMemoryEvent]:
        if expected_version != self.version:
            raise HotNoteConflict(expected_version, self.version)
        content_sha = self.content_hash(content)
        previous_sha = self._current.content_sha256 if self._current else None
        revision = HotNoteRevision(
            revision_id=Uuid7.new(),
            tenant_id=tenant_id,
            session_id=session_id,
            version=self.version + 1,
            content=content,
            content_sha256=content_sha,
            previous_sha256=previous_sha,
            author_id=author_id,
            created_at=now,
        )
        event = DeclarativeMemoryEvent(
            type="memory.hot_note.updated",
            event_id=Uuid7.new(),
            session_id=session_id,
            version=revision.version,
            revision_id=revision.revision_id,
            content_sha256=content_sha,
            actor_id=author_id,
            created_at=now,
            data={
                "note_kind": "agent_summary",
                "previous_sha256": previous_sha,
                "source_refs": list(content.source_refs),
            },
        )
        return revision, event

    @staticmethod
    def content_hash(content: HotNoteContent) -> str:
        canonical = content.model_dump_json()
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

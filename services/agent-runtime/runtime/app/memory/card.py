from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import MemoryCardKind, MemoryCardState

from runtime.app.memory.errors import MemoryInvalidInput

# The card kind set and state enum come from the shared contracts; the L0
# ordering is the runtime-owned presentation order over that single set.
L0_KIND_ORDER: tuple[str, ...] = (
    MemoryCardKind.GOAL.value,
    MemoryCardKind.HOTSPOT.value,
    MemoryCardKind.HYPOTHESIS.value,
    MemoryCardKind.QUESTION.value,
    MemoryCardKind.RETRIEVAL_MANUAL.value,
    MemoryCardKind.SQL_TEMPLATE.value,
    MemoryCardKind.NOTE.value,
    MemoryCardKind.BOOKMARK.value,
)

CARD_EVENT_WRITTEN = "memory.card.written"
CARD_EVENT_TOMBSTONED = "memory.card.tombstoned"

MAX_KEY_CHARS = 200
MAX_VALUE_CHARS = 20000
MAX_REFS = 100
MAX_TAGS = 50
MAX_TAG_CHARS = 64
MAX_IDEMPOTENCY_KEY_CHARS = 200
CARD_PROVENANCE = "agent_summary"


@dataclass(frozen=True)
class MemoryCardDraft:
    """Validated agent-authored card content before persistence."""

    key: str
    kind: MemoryCardKind
    value: str
    refs: tuple[str, ...]
    tags: tuple[str, ...]
    pinned: bool
    idempotency_key: str | None

    @classmethod
    def parse(
        cls,
        *,
        key: Any,
        kind: Any,
        value: Any,
        refs: Any,
        tags: Any = (),
        pinned: Any = False,
        idempotency_key: Any = None,
    ) -> MemoryCardDraft:
        normalized_key = cls._parse_key(key)
        normalized_kind = cls._parse_kind(kind)
        normalized_value = cls._parse_value(value)
        normalized_refs = cls._parse_refs(refs)
        normalized_tags = cls._parse_tags(tags)
        if not isinstance(pinned, bool):
            raise MemoryInvalidInput("pinned 必须是布尔值")
        normalized_idempotency = cls._parse_idempotency_key(idempotency_key)
        return cls(
            key=normalized_key,
            kind=normalized_kind,
            value=normalized_value,
            refs=normalized_refs,
            tags=normalized_tags,
            pinned=pinned,
            idempotency_key=normalized_idempotency,
        )

    @staticmethod
    def _parse_key(key: Any) -> str:
        if not isinstance(key, str) or not key:
            raise MemoryInvalidInput("key 必须是非空字符串")
        if key != key.strip() or any(char.isspace() for char in key):
            raise MemoryInvalidInput("key 不能包含空白字符")
        if len(key) > MAX_KEY_CHARS or "\x00" in key:
            raise MemoryInvalidInput(f"key 长度不能超过 {MAX_KEY_CHARS} 个字符")
        return key

    @staticmethod
    def _parse_kind(kind: Any) -> MemoryCardKind:
        if isinstance(kind, MemoryCardKind):
            return kind
        if not isinstance(kind, str) or kind not in L0_KIND_ORDER:
            raise MemoryInvalidInput(
                "kind 必须是 " + "/".join(L0_KIND_ORDER) + " 之一",
                details={"kind": str(kind)},
            )
        return MemoryCardKind(kind)

    @staticmethod
    def _parse_value(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise MemoryInvalidInput("value 必须是非空字符串")
        if len(value) > MAX_VALUE_CHARS:
            raise MemoryInvalidInput(f"value 长度不能超过 {MAX_VALUE_CHARS} 个字符")
        if "\x00" in value:
            raise MemoryInvalidInput("value 不能包含 NUL 字符")
        return value

    @staticmethod
    def _parse_refs(refs: Any) -> tuple[str, ...]:
        if not isinstance(refs, (list, tuple)):
            raise MemoryInvalidInput("refs 必须是原始记录 UUID 列表")
        if not refs:
            raise MemoryInvalidInput("refs 必填且至少包含一条原始记录引用")
        if len(refs) > MAX_REFS:
            raise MemoryInvalidInput(f"refs 不能超过 {MAX_REFS} 条")
        normalized: list[str] = []
        for item in refs:
            try:
                parsed = str(UUID(str(item)))
            except (ValueError, AttributeError, TypeError) as exc:
                raise MemoryInvalidInput(
                    "refs 的每一项必须是原始记录 UUID", details={"ref": str(item)}
                ) from exc
            if parsed in normalized:
                raise MemoryInvalidInput("refs 不能包含重复记录", details={"ref": parsed})
            normalized.append(parsed)
        return tuple(normalized)

    @staticmethod
    def _parse_tags(tags: Any) -> tuple[str, ...]:
        if tags is None:
            return ()
        if not isinstance(tags, (list, tuple)):
            raise MemoryInvalidInput("tags 必须是字符串列表")
        normalized: list[str] = []
        for item in tags:
            if not isinstance(item, str) or not item.strip():
                raise MemoryInvalidInput("tags 的每一项必须是非空字符串")
            if len(item) > MAX_TAG_CHARS or "\x00" in item:
                raise MemoryInvalidInput(f"tag 长度不能超过 {MAX_TAG_CHARS} 个字符")
            if item in normalized:
                continue
            normalized.append(item)
        if len(normalized) > MAX_TAGS:
            raise MemoryInvalidInput(f"tags 不能超过 {MAX_TAGS} 条")
        return tuple(normalized)

    @staticmethod
    def _parse_idempotency_key(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise MemoryInvalidInput("idempotency_key 必须是非空字符串")
        if len(value) > MAX_IDEMPOTENCY_KEY_CHARS or "\x00" in value:
            raise MemoryInvalidInput(
                f"idempotency_key 长度不能超过 {MAX_IDEMPOTENCY_KEY_CHARS} 个字符"
            )
        return value

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind.value,
            "value": self.value,
            "refs": list(self.refs),
            "tags": list(self.tags),
            "pinned": self.pinned,
        }

    def content_sha256(self) -> str:
        canonical = json.dumps(
            self.canonical_payload(),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def search_document(self) -> str:
        parts = [self.key, self.kind.value, self.value]
        if self.tags:
            parts.append(" ".join(self.tags))
        return "\n".join(parts)


@dataclass(frozen=True)
class MemoryCard:
    """One immutable version of a session memory card."""

    card_id: UUID
    tenant_id: UUID
    session_id: UUID
    key: str
    version: int
    kind: MemoryCardKind
    value: str
    refs: tuple[str, ...]
    tags: tuple[str, ...]
    pinned: bool
    state: MemoryCardState
    superseded_by: UUID | None
    valid_to: datetime | None
    idempotency_key: str | None
    author_user_id: UUID
    actor_kind: str
    actor_id: str
    actor_role: str
    content_sha256: str
    created_at: datetime

    @classmethod
    def active_from_draft(
        cls,
        *,
        draft: MemoryCardDraft,
        card_id: UUID,
        tenant_id: UUID,
        session_id: UUID,
        version: int,
        author_user_id: UUID,
        actor_kind: str,
        actor_id: str,
        actor_role: str,
        created_at: datetime,
    ) -> MemoryCard:
        return cls(
            card_id=card_id,
            tenant_id=tenant_id,
            session_id=session_id,
            key=draft.key,
            version=version,
            kind=draft.kind,
            value=draft.value,
            refs=draft.refs,
            tags=draft.tags,
            pinned=draft.pinned,
            state=MemoryCardState.ACTIVE,
            superseded_by=None,
            valid_to=None,
            idempotency_key=draft.idempotency_key,
            author_user_id=author_user_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            actor_role=actor_role,
            content_sha256=draft.content_sha256(),
            created_at=created_at,
        )

    @classmethod
    def tombstone_from(
        cls,
        *,
        target: MemoryCard,
        card_id: UUID,
        version: int,
        author_user_id: UUID,
        actor_kind: str,
        actor_id: str,
        actor_role: str,
        idempotency_key: str | None,
        created_at: datetime,
    ) -> MemoryCard:
        return cls(
            card_id=card_id,
            tenant_id=target.tenant_id,
            session_id=target.session_id,
            key=target.key,
            version=version,
            kind=target.kind,
            value="",
            refs=target.refs,
            tags=target.tags,
            pinned=False,
            state=MemoryCardState.TOMBSTONED,
            superseded_by=None,
            valid_to=created_at,
            idempotency_key=idempotency_key,
            author_user_id=author_user_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            actor_role=actor_role,
            content_sha256=cls.tombstone_sha256(target.key, target.refs),
            created_at=created_at,
        )

    @staticmethod
    def tombstone_sha256(key: str, refs: tuple[str, ...]) -> str:
        canonical = json.dumps(
            {"key": key, "state": MemoryCardState.TOMBSTONED.value, "refs": list(refs)},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @property
    def is_tombstoned(self) -> bool:
        return self.state is MemoryCardState.TOMBSTONED

    @property
    def l0_order(self) -> tuple[int, str]:
        """L0 injection order: fixed kind order first, then the card key."""
        return (L0_KIND_ORDER.index(self.kind.value), self.key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": str(self.card_id),
            "key": self.key,
            "kind": self.kind.value,
            "version": self.version,
            "value": None if self.is_tombstoned else self.value,
            "refs": list(self.refs),
            "tags": list(self.tags),
            "pinned": self.pinned,
            "state": self.state.value,
            "superseded_by": str(self.superseded_by) if self.superseded_by else None,
            "valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "idempotency_key": self.idempotency_key,
            "author_user_id": str(self.author_user_id),
            "actor_kind": self.actor_kind,
            "actor_id": self.actor_id,
            "actor_role": self.actor_role,
            "content_sha256": self.content_sha256,
            "created_at": self.created_at.isoformat(),
            "provenance": CARD_PROVENANCE,
        }


@dataclass(frozen=True)
class MemoryCardEvent:
    """Declarative memory event emitted for every audited card mutation."""

    type: str
    event_id: UUID
    session_id: UUID
    version: int
    revision_id: UUID
    content_sha256: str
    actor_id: UUID
    created_at: datetime
    actor_kind: str
    memory_actor_id: str
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def written(
        cls, card: MemoryCard, *, superseded_card_id: UUID | None
    ) -> MemoryCardEvent:
        return cls(
            type=CARD_EVENT_WRITTEN,
            event_id=Uuid7.new(),
            session_id=card.session_id,
            version=card.version,
            revision_id=card.card_id,
            content_sha256=card.content_sha256,
            actor_id=card.author_user_id,
            created_at=card.created_at,
            actor_kind=card.actor_kind,
            memory_actor_id=card.actor_id,
            data={
                "card_id": str(card.card_id),
                "key": card.key,
                "kind": card.kind.value,
                "pinned": card.pinned,
                "refs": list(card.refs),
                "tags": list(card.tags),
                "provenance": CARD_PROVENANCE,
                "superseded_card_id": (
                    str(superseded_card_id) if superseded_card_id else None
                ),
            },
        )

    @classmethod
    def tombstoned(
        cls, card: MemoryCard, *, forgotten_card_id: UUID
    ) -> MemoryCardEvent:
        return cls(
            type=CARD_EVENT_TOMBSTONED,
            event_id=Uuid7.new(),
            session_id=card.session_id,
            version=card.version,
            revision_id=card.card_id,
            content_sha256=card.content_sha256,
            actor_id=card.author_user_id,
            created_at=card.created_at,
            actor_kind=card.actor_kind,
            memory_actor_id=card.actor_id,
            data={
                "card_id": str(card.card_id),
                "key": card.key,
                "kind": card.kind.value,
                "pinned": False,
                "refs": list(card.refs),
                "tags": list(card.tags),
                "provenance": CARD_PROVENANCE,
                "forgotten_card_id": str(forgotten_card_id),
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "event_id": str(self.event_id),
            "session_id": str(self.session_id),
            "version": self.version,
            "revision_id": str(self.revision_id),
            "content_sha256": self.content_sha256,
            "actor_id": str(self.actor_id),
            "created_at": self.created_at.isoformat(),
            "actor_kind": self.actor_kind,
            "memory_actor_id": self.memory_actor_id,
            "data": dict(self.data),
        }

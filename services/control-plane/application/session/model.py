from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from sextans_common import Uuid7

STAGES = ("molecule", "formulation", "material")
STATUSES = ("initializing", "initializing_failed", "active", "archived")
MESSAGE_ROLES = ("user", "assistant", "tool", "system")


class SessionError(Exception):
    pass


class InvalidSessionInput(SessionError):
    pass


class SessionNotFound(SessionError):
    pass


class SessionForbidden(SessionError):
    pass


class SessionNotWritable(SessionError):
    pass


@dataclass(frozen=True)
class Session:
    id: UUID
    tenant_id: UUID
    user_id: UUID
    stage: str
    title: str | None
    status: str
    depth: int
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None = None
    parent_session_id: UUID | None = None
    handoff_id: UUID | None = None

    @classmethod
    def create(
        cls,
        *,
        tenant_id: UUID,
        user_id: UUID,
        stage: str,
        title: str | None,
        now: datetime,
    ) -> Session:
        if stage not in STAGES:
            raise InvalidSessionInput(f"unknown stage: {stage}")
        clean_title = (title or "").strip() or "新会话"
        return cls(
            id=Uuid7.new(),
            tenant_id=tenant_id,
            user_id=user_id,
            stage=stage,
            title=clean_title,
            status="active",
            depth=0,
            created_at=now,
            updated_at=now,
        )

    @property
    def accepts_messages(self) -> bool:
        return self.status == "active"

    def archive(self, now: datetime) -> Session:
        if self.status == "archived":
            return self
        return replace(self, status="archived", updated_at=now)


@dataclass(frozen=True)
class Message:
    id: UUID
    tenant_id: UUID
    session_id: UUID
    seq: int
    role: str
    content: list[dict]
    created_at: datetime
    artifact_refs: list[str] | None = None
    skill_activations: list[dict] | None = None
    event_id: str | None = None

    def __post_init__(self) -> None:
        if self.role not in MESSAGE_ROLES:
            raise InvalidSessionInput(f"unknown role: {self.role}")
        if self.seq < 1:
            raise InvalidSessionInput("seq must be positive")


    @staticmethod
    def normalize_content(raw: str | list[dict]) -> list[dict]:
        """Accept plain text or structured content blocks and validate them."""
        if isinstance(raw, str):
            blocks = [{"type": "text", "text": raw}]
        elif isinstance(raw, list):
            blocks = raw
        else:
            raise InvalidSessionInput("content must be a string or list of blocks")
        if not blocks:
            raise InvalidSessionInput("content cannot be empty")
        normalized: list[dict] = []
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "text":
                raise InvalidSessionInput("only text content blocks are supported")
            text = block.get("text")
            if not isinstance(text, str) or not text.strip():
                raise InvalidSessionInput("text block cannot be empty")
            normalized.append({"type": "text", "text": text})
        return normalized

    @staticmethod
    def text_of(blocks: list[dict]) -> str:
        return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")

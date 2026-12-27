from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from sextans.common import Uuid7

STAGES = ("molecule", "formulation", "material")
SESSION_KINDS = ("research_task", "legacy_stage")
STATUSES = ("initializing", "initializing_failed", "active", "archived")
MESSAGE_ROLES = ("user", "assistant", "tool", "system")
MESSAGE_STATUSES = ("completed", "cancelled")
RUN_STATES = ("idle", "running", "interrupted", "waiting", "cancelled", "archive_failed")
REVIEW_MODES = ("auto", "manual")
TOOL_CALL_STATUSES = ("pending", "success", "error", "timeout")
TERMINAL_TOOL_CALL_STATUSES = ("success", "error", "timeout")
REVIEW_RESULTS = ("allow", "escalate", "deny")
EVENT_CURSOR_TAIL = "$"
EVENT_CURSOR_ENTRY_ID = re.compile(r"^\d{1,20}-\d{1,20}$")
DEFAULT_MAX_SESSION_TITLE_LENGTH = 200
DEFAULT_MAX_MESSAGE_CONTENT_LENGTH = 10000
# A running session's lease must outlive the runtime's whole-run timeout (300s by
# default) so a healthy long run is never reclaimed by a concurrent message; events
# refresh the lease while the run is alive.
DEFAULT_RUN_LEASE_SECONDS = 600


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


class HistoricalSessionReadOnly(SessionNotWritable):
    def __init__(self) -> None:
        super().__init__("historical stage session is read-only")


class InterruptNotPending(SessionError):
    pass


class SessionBusy(SessionError):
    """Raised when a session already has an active run or awaits confirmation."""

    def __init__(self, run_state: str) -> None:
        self.run_state = run_state
        super().__init__(f"session is {run_state}")


class RuntimeRateLimited(SessionError):
    """Raised when the agent runtime rejects a request due to capacity limits."""

    def __init__(self, message: str, *, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class ResumeRecord:
    """A completed interrupt resume remembered for idempotent retries."""

    interrupt_id: str
    run_id: str
    fingerprint: str | None

    def replay(self, interrupt_id: str, fingerprint: str) -> str:
        if self.interrupt_id != interrupt_id or self.fingerprint != fingerprint:
            raise InterruptNotPending("idempotency key belongs to another confirmation request")
        return self.run_id


@dataclass(frozen=True)
class EventCursor:
    """Resume position in a session's event stream: the tail or a stream entry id."""

    value: str

    def __post_init__(self) -> None:
        if self.value != EVENT_CURSOR_TAIL and not EVENT_CURSOR_ENTRY_ID.fullmatch(self.value):
            raise InvalidSessionInput("invalid event cursor")

    @property
    def is_tail(self) -> bool:
        return self.value == EVENT_CURSOR_TAIL


@dataclass(frozen=True)
class Session:
    id: UUID
    tenant_id: UUID
    user_id: UUID
    stage: str | None
    title: str | None
    status: str
    depth: int
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None = None
    parent_session_id: UUID | None = None
    handoff_id: UUID | None = None
    review_mode: str = "auto"
    run_state: str = "idle"
    active_run_id: str | None = None
    waiting_for: list[dict] | None = None
    last_event_id: str | None = None
    read_only: bool = False
    run_claimed_at: datetime | None = None
    kind: str = "legacy_stage"
    last_run_id: str | None = None

    def __post_init__(self) -> None:
        if self.run_state not in RUN_STATES:
            raise InvalidSessionInput(f"unknown run state: {self.run_state}")
        if self.kind not in SESSION_KINDS:
            raise InvalidSessionInput(f"unknown session kind: {self.kind}")
        if self.kind == "research_task" and self.stage is not None:
            raise InvalidSessionInput("a research task has no fixed stage")
        if self.kind == "legacy_stage" and self.stage not in STAGES:
            raise InvalidSessionInput(f"unknown stage: {self.stage}")

    @classmethod
    def create(
        cls,
        *,
        tenant_id: UUID,
        user_id: UUID,
        stage: str | None = None,
        title: str | None = None,
        now: datetime,
        max_title_length: int = DEFAULT_MAX_SESSION_TITLE_LENGTH,
    ) -> Session:
        if stage is not None:
            raise InvalidSessionInput("legacy stage sessions can no longer be created")
        kind = "research_task"
        clean_title = cls._validated_title(title, max_title_length)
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
            review_mode="auto",
            kind=kind,
        )

    @classmethod
    def create_downstream(
        cls,
        *,
        parent: Session,
        handoff_id: UUID,
        stage: str,
        title: str | None,
        now: datetime,
        max_title_length: int = DEFAULT_MAX_SESSION_TITLE_LENGTH,
    ) -> Session:
        if stage not in STAGES:
            raise InvalidSessionInput(f"unknown stage: {stage}")
        depth = parent.depth + 1
        if depth > 3:
            raise InvalidSessionInput("maximum handoff depth exceeded")
        clean_title = cls._derived_title(title, max_title_length)
        return cls(
            id=Uuid7.new(),
            tenant_id=parent.tenant_id,
            user_id=parent.user_id,
            stage=stage,
            title=clean_title,
            status="initializing",
            depth=depth,
            created_at=now,
            updated_at=now,
            parent_session_id=parent.id,
            handoff_id=handoff_id,
            review_mode="auto",
        )

    @staticmethod
    def _clean_title(title: str | None) -> str:
        return (title or "").strip() or "新会话"

    @classmethod
    def _validated_title(cls, title: str | None, max_title_length: int) -> str:
        """User-supplied titles must fit the limit; over-long input is rejected."""
        clean = cls._clean_title(title)
        if len(clean) > max_title_length:
            raise InvalidSessionInput(f"title exceeds {max_title_length} characters")
        return clean

    @classmethod
    def _derived_title(cls, title: str | None, max_title_length: int) -> str:
        """Derived handoff titles append a stage label, so they are truncated to fit."""
        return cls._clean_title(title)[:max_title_length]

    def require_writable(self) -> None:
        if self.kind == "legacy_stage":
            raise HistoricalSessionReadOnly()
        if self.status != "active" or self.read_only:
            raise SessionNotWritable(f"session status is {self.status}")

    def retry_handoff_initialization(self) -> bool:
        """Decide whether the session's handoff first turn must be re-enqueued.

        Historical stage sessions stay read-only and sessions flagged read-only
        cannot be retried. An active session has already finished initializing and
        needs no retry; only the initializing states may enqueue another attempt.
        """
        if self.kind == "legacy_stage":
            raise HistoricalSessionReadOnly()
        if self.read_only:
            raise SessionNotWritable(f"session status is {self.status}")
        if self.status == "active":
            return False
        if self.status not in ("initializing", "initializing_failed"):
            raise SessionNotWritable(f"session status is {self.status}")
        return True

    def accepts_initialization_failure(self, run_id: str | None) -> bool:
        """Handoff first-turn failure must belong to the run that last owned the session.

        The failure is emitted after its run ended, outside the run owner, so ownership
        is proven by the last run id applied to the session. Redelivery of an older
        attempt's failure after a retry cleared or replaced that owner is stale.
        """
        if not run_id or run_id != self.last_run_id:
            return False
        if self.status not in ("initializing", "initializing_failed", "active"):
            return False
        return self.run_state in ("idle", "cancelled", "archive_failed") and (
            self.active_run_id is None
        )

    @property
    def accepts_messages(self) -> bool:
        return self.status == "active" and self.kind == "research_task" and not self.read_only

    @property
    def can_handoff(self) -> bool:
        return (
            self.kind == "legacy_stage"
            and self.status == "active"
            and self.depth < 2
            and self.stage != "material"
        )

    @property
    def is_busy(self) -> bool:
        return self.run_state != "idle"

    @property
    def history_completeness(self) -> str:
        # Conversation rows are not the complete raw execution archive planned in #116.
        return "not_declared"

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
    status: str = "completed"

    def __post_init__(self) -> None:
        if self.role not in MESSAGE_ROLES:
            raise InvalidSessionInput(f"unknown role: {self.role}")
        if self.status not in MESSAGE_STATUSES:
            raise InvalidSessionInput(f"unknown message status: {self.status}")
        if self.seq < 1:
            raise InvalidSessionInput("seq must be positive")

    @staticmethod
    def normalize_content(
        raw: str | list[dict], *, max_text_length: int | None = None
    ) -> list[dict]:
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
        if max_text_length is not None:
            total = sum(len(block["text"]) for block in normalized)
            if total > max_text_length:
                raise InvalidSessionInput(f"content exceeds {max_text_length} characters")
        return normalized

    @staticmethod
    def text_of(blocks: list[dict]) -> str:
        return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")


@dataclass(frozen=True)
class ToolCall:
    id: UUID
    tenant_id: UUID
    session_id: UUID
    tool_call_id: str
    mcp_server: str
    tool_name: str
    input: dict[str, Any]
    status: str
    created_at: datetime
    message_id: UUID | None = None
    output: Any = None
    error: dict[str, Any] | None = None
    duration_ms: int | None = None
    review_result: str | None = None
    review_reason: str | None = None

    def __post_init__(self) -> None:
        if self.status not in TOOL_CALL_STATUSES:
            raise InvalidSessionInput(f"unknown tool call status: {self.status}")
        if self.review_result is not None and self.review_result not in REVIEW_RESULTS:
            raise InvalidSessionInput(f"unknown review result: {self.review_result}")

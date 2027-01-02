from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol
from uuid import UUID

from langchain_core.messages import AnyMessage

from runtime.app.archive.model import ArchiveRecord
from runtime.app.compaction.model import (
    CompactionView,
    ContextProjection,
    ProjectionBuildInput,
    ProjectionSlot,
)
from runtime.app.compaction.settings import UserCompactionSettings
from runtime.app.context import ContextWindow


class CompactionBudget(Protocol):
    """Token estimation and prompt-copy bounding owned by context budget."""

    @property
    def input_budget_tokens(self) -> int: ...

    @property
    def message_overhead_tokens(self) -> int: ...

    def estimate_text(self, text: str) -> int: ...

    def estimate_message(self, message: AnyMessage) -> int: ...

    def estimate_prompt_tokens(
        self,
        system_prompt: str,
        schemas: Sequence[dict[str, Any]],
        messages: Sequence[AnyMessage],
    ) -> int: ...

    def truncate_text_to_tokens(self, text: str, max_tokens: int) -> str: ...

    def fit_system_prompt(self, system_prompt: str, limit_tokens: int) -> str: ...

    def normalize_tool_outputs(
        self, messages: Sequence[AnyMessage]
    ) -> list[AnyMessage]: ...

    def fit(
        self,
        system_prompt: str,
        messages: Sequence[AnyMessage],
        *,
        extra_tokens: int = 0,
    ) -> ContextWindow: ...


class ArchiveSequenceLookup(Protocol):
    """Resolves archive record sequences scoped to one session and actor."""

    async def sequences_for(
        self,
        session_id: UUID,
        record_ids: Sequence[UUID],
        *,
        actor_kind: str,
        actor_id: str,
    ) -> dict[UUID, int]: ...


class ArchiveRecordLister(Protocol):
    async def list_records(self, session_id: UUID) -> list[ArchiveRecord]: ...


class CanonicalContentReader(Protocol):
    """Reads full canonical content records for one actor, excluding snapshots."""

    async def content_records(
        self,
        session_id: UUID,
        *,
        actor_kind: str,
        actor_id: str,
        record_ids: Sequence[UUID],
        tool_call_ids: Sequence[str],
        to_seq: int,
    ) -> list[ArchiveRecord]: ...


class CompactionTrajectory(Protocol):
    """Archive write/read seam used by compaction without importing execution stack."""

    async def append(
        self,
        state: dict[str, Any],
        kind: str,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        references: list[UUID] | tuple[UUID, ...] = (),
        record_id: UUID | None = None,
    ) -> Any | None: ...

    async def ensure_messages(self, state: dict[str, Any]) -> None: ...

    def reference_for_message(self, state: dict[str, Any], message: Any) -> UUID | None: ...

    async def list_records(self, session_id: UUID) -> list[ArchiveRecord]: ...


class CompactionSettingsReader(Protocol):
    """Reads the current user's compaction fractions before a model call."""

    async def settings_for(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        request_id: str,
    ) -> UserCompactionSettings: ...


class PromptCompactor(Protocol):
    """Pre-model hook producing a compacted context view when applicable."""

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
    ) -> CompactionView | None: ...


class ProjectionAlgorithm(Protocol):
    """Versioned deterministic builder for context projections and slots."""

    @property
    def version(self) -> str: ...

    def build(
        self, data: ProjectionBuildInput
    ) -> tuple[ContextProjection, tuple[ProjectionSlot, ...]]: ...

    def content_hash_for(
        self,
        *,
        algorithm_version: str,
        session_id: UUID,
        thread_id: str,
        from_seq: int,
        to_seq: int,
        tail_start_message_id: str | None,
        covered_message_ids: Sequence[str],
        head_opening: str,
        slots: Sequence[ProjectionSlot],
    ) -> str: ...

    def render_text_for(
        self,
        *,
        content_hash: str,
        from_seq: int,
        to_seq: int,
        tail_start_sequence: int | None,
        tail_start_message_id: str | None,
        covered_count: int,
        head_opening: str,
        opening_record_id: UUID | None,
        opening_sequence: int | None,
        algorithm_version: str,
        ledger_body: str = "",
        evidence_body: str = "",
    ) -> str: ...


class ProjectionAlgorithmRegistry(Protocol):
    """Inner seam for resolving versioned projection algorithms."""

    @property
    def default_version(self) -> str: ...

    def resolve(self, version: str | None = None) -> ProjectionAlgorithm: ...

class ManualCheckpointReader(Protocol):
    """Reads one execution thread's checkpoint snapshot without mutating it."""

    async def checkpoint_for(
        self, session_id: UUID, execution_id: str | None = None
    ) -> Any: ...


class CompactionPromptSource(Protocol):
    """Composes the same system block and tool schemas used by model calls."""

    def schemas_for(self, state: dict[str, Any]) -> list[dict[str, Any]]: ...

    def system_block(
        self, state: dict[str, Any], l0_section: str | None = None
    ) -> str: ...

    async def memory_l0_section(self, state: dict[str, Any]) -> str | None: ...


class SessionExistenceLookup(Protocol):
    """Checks that a session row exists for the given tenant."""

    async def exists(self, session_id: UUID, tenant_id: UUID) -> bool: ...

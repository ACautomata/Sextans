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
from runtime.app.context import ContextWindow


class CompactionBudget(Protocol):
    """Token estimation and prompt-copy bounding owned by context budget."""

    @property
    def input_budget_tokens(self) -> int: ...

    @property
    def message_overhead_tokens(self) -> int: ...

    def estimate_text(self, text: str) -> int: ...

    def estimate_message(self, message: AnyMessage) -> int: ...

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
    ) -> CompactionView | None: ...


class ProjectionAlgorithm(Protocol):
    """Versioned deterministic builder for context projections and slots."""

    @property
    def version(self) -> str: ...

    def build(
        self, data: ProjectionBuildInput
    ) -> tuple[ContextProjection, tuple[ProjectionSlot, ...]]: ...

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field

from runtime.app.compaction.model import (
    BackfillRequest,
    RebuildBatchResult,
    RebuildRequest,
    RebuildResult,
)


class RebuildProjectionHttpRequest(BaseModel):
    """Internal HTTP request to rebuild one projection window from archive."""

    tenant_id: UUID
    thread_id: str = Field(min_length=1)
    from_seq: int = Field(ge=1)
    to_seq: int = Field(ge=1)
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    algorithm_version: str | None = None
    activate: bool = False

    def to_domain(self, session_id: UUID) -> RebuildRequest:
        return RebuildRequest(
            session_id=session_id,
            thread_id=self.thread_id,
            from_seq=self.from_seq,
            to_seq=self.to_seq,
            actor_kind=self.actor_kind,
            actor_id=self.actor_id,
            algorithm_version=self.algorithm_version,
            activate=self.activate,
        )


class RebuildProjectionHttpResponse(BaseModel):
    """Internal HTTP response describing one persisted rebuild candidate."""

    projection_id: str
    session_id: str
    thread_id: str
    from_seq: int
    to_seq: int
    content_hash: str
    algorithm_version: str
    token_count: int
    inserted: bool
    activated: bool
    dry_run: bool = False

    @classmethod
    def from_result(cls, result: RebuildResult) -> RebuildProjectionHttpResponse:
        projection = result.projection
        return cls(
            projection_id=str(projection.projection_id),
            session_id=str(projection.session_id),
            thread_id=projection.thread_id,
            from_seq=projection.from_seq,
            to_seq=projection.to_seq,
            content_hash=projection.content_hash,
            algorithm_version=projection.algorithm_version,
            token_count=projection.token_count,
            inserted=result.inserted,
            activated=result.activated,
            dry_run=result.dry_run,
        )


class BackfillProjectionHttpRequest(BaseModel):
    """Internal HTTP request for controlled repeatable projection backfill."""

    tenant_id: UUID
    thread_id: str = Field(min_length=1)
    ranges: list[tuple[int, int]] = Field(default_factory=list)
    actor_kind: str = "main_assistant"
    actor_id: str = "main"
    algorithm_version: str | None = None
    activate: bool = False
    dry_run: bool = False

    def to_domain(self, session_id: UUID) -> BackfillRequest:
        return BackfillRequest(
            session_id=session_id,
            thread_id=self.thread_id,
            ranges=tuple((int(start), int(end)) for start, end in self.ranges),
            actor_kind=self.actor_kind,
            actor_id=self.actor_id,
            algorithm_version=self.algorithm_version,
            activate=self.activate,
            dry_run=self.dry_run,
        )


class BackfillProjectionHttpResponse(BaseModel):
    """Internal HTTP response summarizing one backfill batch."""

    algorithm_version: str
    dry_run: bool
    count: int
    results: list[RebuildProjectionHttpResponse]

    @classmethod
    def from_batch(cls, batch: RebuildBatchResult) -> BackfillProjectionHttpResponse:
        return cls(
            algorithm_version=batch.algorithm_version,
            dry_run=batch.dry_run,
            count=len(batch.results),
            results=[
                RebuildProjectionHttpResponse.from_result(item)
                for item in batch.results
            ],
        )

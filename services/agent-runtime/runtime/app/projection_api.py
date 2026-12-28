from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field

from runtime.app.compaction.model import RebuildRequest, RebuildResult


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
        )

from __future__ import annotations

from runtime.app.compaction.model import (
    BackfillRequest,
    ProjectionRebuildError,
    RebuildBatchResult,
    RebuildRequest,
    RebuildResult,
)
from runtime.app.compaction.ports import (
    ArchiveRecordLister,
    ProjectionAlgorithm,
)
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import ProjectionRepository
from runtime.app.compaction.timeline import CanonicalTimeline


class ProjectionRebuilder:
    """Rebuilds deterministic projections from canonical raw archive records."""

    def __init__(
        self,
        *,
        repository: ProjectionRepository,
        archive: ArchiveRecordLister,
        registry: AlgorithmRegistry,
    ) -> None:
        self._repository = repository
        self._archive = archive
        self._registry = registry

    async def rebuild(self, request: RebuildRequest) -> RebuildResult:
        algorithm = self._registry.resolve(request.algorithm_version)
        timeline = CanonicalTimeline(await self._archive.list_records(request.session_id))
        return await self._rebuild_loaded(request, timeline, algorithm)

    async def backfill(self, request: BackfillRequest) -> RebuildBatchResult:
        algorithm = self._registry.resolve(request.algorithm_version)
        timeline = CanonicalTimeline(
            await self._archive.list_records(request.session_id)
        )
        items = timeline.window_requests(request, algorithm.version)
        results = tuple(
            [await self._rebuild_loaded(item, timeline, algorithm) for item in items]
        )
        return RebuildBatchResult(
            algorithm_version=algorithm.version,
            results=results,
        )

    async def _rebuild_loaded(
        self,
        request: RebuildRequest,
        timeline: CanonicalTimeline,
        algorithm: ProjectionAlgorithm,
    ) -> RebuildResult:
        build_input = timeline.build_input(request)
        projection, slots = algorithm.build(build_input)

        existing = await self._repository.get_projection(projection.projection_id)
        stored = await self._repository.save_candidate(projection, slots)
        persisted = await self._repository.get_projection(stored.projection_id)
        if persisted is None or persisted.content_hash != projection.content_hash:
            raise ProjectionRebuildError(
                f"rebuilt projection {projection.projection_id} failed persistence verification"
            )

        activated = False
        if request.activate:
            await self._repository.activate(
                request.thread_id, persisted.projection_id
            )
            active = await self._repository.get_active(request.thread_id)
            activated = (
                active is not None
                and active.projection_id == persisted.projection_id
            )
        return RebuildResult(
            projection=persisted,
            inserted=existing is None,
            activated=activated,
        )

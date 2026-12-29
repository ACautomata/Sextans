from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from application.archive.access import RawArchiveAccessPolicy, RuntimeActor
from application.archive.exceptions import (
    RawRecordIntegrityError,
    RawRecordNotFound,
)
from application.archive.model import (
    RawArchiveAnomaly,
    RawArchiveDraft,
    RawArchiveRecord,
    RawArchiveSearchBackfillReport,
    RawArchiveSearchCandidate,
    RawArchiveStatus,
)
from application.archive.repository import RawArchiveRepository, RawArchiveSearchRepository
from application.archive.search import RawArchiveSearchIndexPolicy
from application.archive.serialization import RawArchiveSerializer
from application.archive.storage import RawObjectStore
from application.identity.model import User
from application.session.access import SessionAccessGuard

logger = logging.getLogger(__name__)


class ReadRawArchive:
    def __init__(self, sessions: SessionAccessGuard, archive: RawArchiveRepository) -> None:
        self._sessions = sessions
        self._archive = archive

    def list(self, user: User, session_id: UUID) -> list[RawArchiveRecord]:
        self._sessions.load(user, session_id)
        return self._archive.list_for_session(user.tenant_id, session_id)

    def get(self, user: User, session_id: UUID, record_id: UUID) -> RawArchiveRecord:
        self._sessions.load(user, session_id)
        return self._archive.get(user.tenant_id, session_id, record_id)

    def get_for_runtime_actor(
        self,
        user: User,
        session_id: UUID,
        record_id: UUID,
        actor: RuntimeActor,
    ) -> RawArchiveRecord:
        session = self._sessions.load(user, session_id)
        record = self._archive.get(user.tenant_id, session_id, record_id)
        RawArchiveAccessPolicy().authorize(actor, user, session, record)
        return record

    def status(self, user: User, session_id: UUID) -> RawArchiveStatus:
        self._sessions.load(user, session_id)
        return self._archive.status(user.tenant_id, session_id)

    def reconcile(self, user: User, session_id: UUID) -> list[RawArchiveAnomaly]:
        self._sessions.load(user, session_id)
        return self._archive.reconcile(user.tenant_id, session_id)


class AppendRawArchive:
    def __init__(self, repository: RawArchiveRepository) -> None:
        self._repository = repository

    async def execute(self, draft: RawArchiveDraft) -> RawArchiveRecord:
        return await asyncio.to_thread(self._repository.append, draft)


class BackfillRawArchiveSearch:
    """Idempotently indexes completed canonical archive objects missing from search."""

    def __init__(
        self,
        repository: RawArchiveSearchRepository,
        objects: RawObjectStore,
        policy: RawArchiveSearchIndexPolicy,
        batch_size: int = 500,
    ) -> None:
        self._repository = repository
        self._objects = objects
        self._policy = policy
        self._batch_size = max(1, min(batch_size, 2000))

    def execute(self, max_records: int | None = None) -> RawArchiveSearchBackfillReport:
        indexed = 0
        anomalies: list[RawArchiveAnomaly] = []
        after: tuple[UUID, int] | None = None
        if max_records is not None and max_records <= 0:
            return RawArchiveSearchBackfillReport(0, 0)
        while True:
            batch = self._repository.missing_candidates(self._batch_size, after=after)
            if not batch:
                return self._report(indexed, anomalies)
            for candidate in batch:
                after = (candidate.session_id, candidate.sequence)
                inserted, failure = self._index_candidate(candidate)
                if inserted:
                    indexed += 1
                if failure is not None:
                    anomalies.append(failure)
                if max_records is not None and indexed >= max_records:
                    return self._report(indexed, anomalies)

    def _index_candidate(
        self, candidate: RawArchiveSearchCandidate
    ) -> tuple[bool, RawArchiveAnomaly | None]:
        try:
            raw = self._objects.get(candidate.object_key)
            RawArchiveSerializer.verify(candidate.sha256, raw)
            content_text = raw.decode("utf-8")
        except (
            RawRecordNotFound,
            RawRecordIntegrityError,
            KeyError,
            ValueError,
        ) as exc:
            if isinstance(exc, (RawRecordNotFound, KeyError)):
                kind = "missing_final_object"
            elif isinstance(exc, RawRecordIntegrityError):
                kind = "hash_mismatch"
            else:
                kind = "unreadable_object"
            logger.warning(
                "skipping unreadable archive object during search backfill "
                "record_id=%s object_key=%s reason=%s: %s",
                candidate.record_id,
                candidate.object_key,
                kind,
                exc,
            )
            return False, RawArchiveAnomaly(
                kind=kind,
                object_key=candidate.object_key,
                record_id=candidate.record_id,
                detail=str(exc),
            )
        entry = self._policy.entry_for(candidate, content_text)
        if entry is None or not self._repository.insert_entry(entry):
            return False, None
        return True, None

    @staticmethod
    def _report(
        indexed: int, anomalies: list[RawArchiveAnomaly]
    ) -> RawArchiveSearchBackfillReport:
        return RawArchiveSearchBackfillReport(
            indexed=indexed, skipped=len(anomalies), anomalies=tuple(anomalies)
        )

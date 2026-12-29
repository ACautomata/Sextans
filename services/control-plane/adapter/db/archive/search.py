from __future__ import annotations

from uuid import UUID

from adapter.storage.archive import MinioRawArchiveStore
from application.archive.model import (
    RawArchiveDraft,
    RawArchiveSearchCandidate,
    RawArchiveSearchEntry,
)
from application.archive.search import RawArchiveSearchIndexPolicy
from application.archive.storage import RawObjectStore
from django.conf import settings
from django.db import connections

INSERT_ENTRY_SQL = """
INSERT INTO session.raw_archive_search_entry (
    record_id, tenant_id, user_id, session_id, actor_kind, actor_id, role, kind,
    sequence, content_text, tsv_bigram, sha256, byte_length, created_at
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, to_tsvector('simple', %s), %s, %s, %s
)
ON CONFLICT (record_id) DO NOTHING
"""

MISSING_CANDIDATES_SQL = """
SELECT r.id, r.tenant_id, r.user_id, r.session_id, r.sequence, r.actor_kind, r.actor_id,
       r.role, r.kind, r.object_key, r.sha256, r.byte_length, r.created_at
FROM session.raw_archive_record r
WHERE r.complete = TRUE AND r.completed_at IS NOT NULL AND r.object_key IS NOT NULL
  AND r.kind <> 'model.request'
  AND NOT EXISTS (
      SELECT 1 FROM session.raw_archive_search_entry e WHERE e.record_id = r.id
  )
ORDER BY r.session_id, r.sequence
LIMIT %s
"""

MISSING_CANDIDATES_AFTER_SQL = """
SELECT r.id, r.tenant_id, r.user_id, r.session_id, r.sequence, r.actor_kind, r.actor_id,
       r.role, r.kind, r.object_key, r.sha256, r.byte_length, r.created_at
FROM session.raw_archive_record r
WHERE r.complete = TRUE AND r.completed_at IS NOT NULL AND r.object_key IS NOT NULL
  AND r.kind <> 'model.request'
  AND (r.session_id, r.sequence) > (%s, %s)
  AND NOT EXISTS (
      SELECT 1 FROM session.raw_archive_search_entry e WHERE e.record_id = r.id
  )
ORDER BY r.session_id, r.sequence
LIMIT %s
"""


class DjangoRawArchiveSearchRepository:
    """Derived canonical search projection in Postgres; raw archive stays append-only."""

    def __init__(
        self,
        policy: RawArchiveSearchIndexPolicy | None = None,
        objects: RawObjectStore | None = None,
    ) -> None:
        self._policy = policy or RawArchiveSearchIndexPolicy()
        self._objects = objects

    def objects(self) -> RawObjectStore:
        if self._objects is not None:
            return self._objects
        configured = getattr(settings, "RAW_ARCHIVE_STORE", None)
        if configured is not None:
            return configured
        return MinioRawArchiveStore.from_settings()

    def insert_entry(self, entry: RawArchiveSearchEntry) -> bool:
        with connections["session"].cursor() as cursor:
            cursor.execute(
                INSERT_ENTRY_SQL,
                [
                    str(entry.record_id), str(entry.tenant_id), str(entry.user_id),
                    str(entry.session_id), entry.actor_kind, entry.actor_id, entry.role,
                    entry.kind, entry.sequence, entry.content_text, entry.document_tokens,
                    entry.sha256, entry.byte_length, entry.created_at,
                ],
            )
            return cursor.rowcount == 1

    def missing_candidates(
        self, limit: int, after: tuple[UUID, int] | None = None
    ) -> list[RawArchiveSearchCandidate]:
        with connections["session"].cursor() as cursor:
            if after is None:
                cursor.execute(MISSING_CANDIDATES_SQL, [limit])
            else:
                cursor.execute(
                    MISSING_CANDIDATES_AFTER_SQL,
                    [str(after[0]), after[1], limit],
                )
            rows = cursor.fetchall()
        return [self._candidate(row) for row in rows]

    def index_draft(
        self, draft: RawArchiveDraft, record_id: UUID, sequence: int, object_key: str
    ) -> bool:
        candidate = RawArchiveSearchCandidate(
            record_id=record_id,
            tenant_id=draft.tenant_id,
            user_id=draft.user_id,
            session_id=draft.session_id,
            sequence=sequence,
            actor_kind=draft.actor_kind,
            actor_id=draft.actor_id,
            role=draft.role,
            kind=draft.kind,
            object_key=object_key,
            sha256=draft.sha256,
            byte_length=len(draft.payload_bytes),
            created_at=draft.now,
        )
        entry = self._policy.entry_for(candidate, draft.payload_text)
        if entry is None:
            return False
        return self.insert_entry(entry)

    @staticmethod
    def _candidate(row: tuple) -> RawArchiveSearchCandidate:
        return RawArchiveSearchCandidate(
            record_id=row[0],
            tenant_id=row[1],
            user_id=row[2],
            session_id=row[3],
            sequence=row[4],
            actor_kind=row[5],
            actor_id=row[6],
            role=row[7],
            kind=row[8],
            object_key=row[9],
            sha256=row[10],
            byte_length=row[11],
            created_at=row[12],
        )

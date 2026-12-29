from __future__ import annotations

import logging
from uuid import UUID, uuid4

from adapter.db.archive.models import RawArchiveRecord as RawArchiveRecordRow
from adapter.db.archive.search import DjangoRawArchiveSearchRepository
from adapter.storage.archive import MinioRawArchiveStore
from application.archive.exceptions import (
    RawArchiveUnavailable,
    RawRecordIntegrityError,
    RawRecordNotFound,
)
from application.archive.model import (
    RawArchiveAnomaly,
    RawArchiveDraft,
    RawArchiveRecord,
    RawArchiveStatus,
)
from application.archive.repository import RawArchiveSearchRepository
from application.archive.serialization import RawArchiveSerializer
from application.archive.storage import RawObjectStore
from django.conf import settings
from django.db import DatabaseError, connections, transaction
from django.db.models import Max, Q

logger = logging.getLogger(__name__)


class DjangoRawArchiveRepository:
    """Control-plane reader and integration writer for the permanent append-only archive."""

    def __init__(
        self,
        objects: RawObjectStore | None = None,
        search: RawArchiveSearchRepository | None = None,
    ) -> None:
        self._objects = objects
        self._search = search

    def _store(self) -> RawObjectStore:
        if self._objects is not None:
            return self._objects
        configured = getattr(settings, "RAW_ARCHIVE_STORE", None)
        return configured if configured is not None else MinioRawArchiveStore.from_settings()

    @staticmethod
    def _keys(draft: RawArchiveDraft, record_id: UUID) -> tuple[str, str]:
        scope = f"{draft.tenant_id}/{draft.session_id}/{record_id}"
        return (
            f"raw-staging/{scope}/{draft.sha256}.json",
            f"raw/{scope}/{draft.sha256}.json",
        )

    def append(self, draft: RawArchiveDraft) -> RawArchiveRecord:
        record_id = uuid4()
        staging, final = self._keys(draft, record_id)
        store = self._store()
        try:
            store.put(staging, draft.payload_bytes, "application/json")
            RawArchiveSerializer.verify(draft.sha256, store.get(staging))
            with transaction.atomic(using="session"):
                with connections["session"].cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 116))",
                        [str(draft.session_id)],
                    )
                rows = RawArchiveRecordRow.objects.using("session").filter(
                    session_id=draft.session_id
                )
                last = rows.order_by("-sequence").first()
                sequence = (last.sequence if last else 0) + 1
                RawArchiveRecordRow.objects.using("session").create(
                    id=record_id,
                    tenant_id=draft.tenant_id,
                    user_id=draft.user_id,
                    session_id=draft.session_id,
                    run_id=draft.run_id,
                    sequence=sequence,
                    actor_kind=draft.actor_kind,
                    actor_id=draft.actor_id,
                    role=draft.role,
                    kind=draft.kind,
                    object_key=final,
                    staging_key=staging,
                    sha256=draft.sha256,
                    byte_length=len(draft.payload_bytes),
                    source=draft.source,
                    complete=False,
                    integrity="pending",
                    staged_at=draft.now,
                    created_at=draft.now,
                    correlation_id=draft.correlation_id,
                    causation_id=draft.causation_id,
                    record_refs=list(draft.references),
                )
            store.promote(staging, final)
            RawArchiveSerializer.verify(draft.sha256, store.get(final))
            with (
                transaction.atomic(using="session"),
                connections["session"].cursor() as cursor,
            ):
                cursor.execute("SELECT complete_raw_archive_record(%s)", [record_id])
                if cursor.fetchone() is None:
                    raise RawArchiveUnavailable("archive completion metadata is missing")
            self._index_search(draft, record_id, sequence, final)
            store.discard_staging(staging)
        except (RawArchiveUnavailable, RawRecordIntegrityError):
            raise
        except Exception as exc:
            raise RawArchiveUnavailable("raw archive metadata unavailable") from exc
        return self.get(draft.tenant_id, draft.session_id, record_id)

    def _index_search(
        self, draft: RawArchiveDraft, record_id: UUID, sequence: int, object_key: str
    ) -> None:
        """Best-effort derived search write; gaps are logged and filled by backfill."""
        try:
            search = self._search or DjangoRawArchiveSearchRepository()
            with transaction.atomic(using="session"):
                search.index_draft(draft, record_id, sequence, object_key)
        except Exception as exc:
            logger.warning(
                "raw archive search index write deferred to backfill record_id=%s: %s",
                record_id,
                exc,
            )

    @staticmethod
    def _read(row: RawArchiveRecordRow, store: RawObjectStore) -> RawArchiveRecord:
        if not row.complete or row.completed_at is None or not row.object_key:
            raise RawRecordNotFound(str(row.id))
        raw = store.get(row.object_key)
        RawArchiveSerializer.verify(row.sha256, raw)
        if len(raw) != row.byte_length:
            raise RawRecordIntegrityError(f"archive record {row.id} has the wrong byte length")
        text = raw.decode("utf-8")
        return RawArchiveRecord(
            id=row.id,
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            session_id=row.session_id,
            run_id=row.run_id,
            sequence=row.sequence,
            actor_kind=row.actor_kind,
            actor_id=row.actor_id,
            role=row.role,
            kind=row.kind,
            payload=RawArchiveSerializer.decode(raw),
            payload_text=text,
            sha256=row.sha256,
            source=row.source,
            integrity=row.integrity,
            created_at=row.created_at,
            correlation_id=row.correlation_id,
            causation_id=row.causation_id,
            references=tuple(row.record_refs or []),
        )

    def get(self, tenant_id: UUID, session_id: UUID, record_id: UUID) -> RawArchiveRecord:
        try:
            row = RawArchiveRecordRow.objects.using("session").get(
                tenant_id=tenant_id, session_id=session_id, id=record_id
            )
        except RawArchiveRecordRow.DoesNotExist as exc:
            raise RawRecordNotFound(str(record_id)) from exc
        except DatabaseError as exc:
            raise RawArchiveUnavailable("raw archive metadata unavailable") from exc
        return self._read(row, self._store())

    def list_for_session(self, tenant_id: UUID, session_id: UUID) -> list[RawArchiveRecord]:
        try:
            rows = (
                RawArchiveRecordRow.objects.using("session")
                .filter(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    complete=True,
                    completed_at__isnull=False,
                )
                .order_by("sequence")
            )
            return [self._read(row, self._store()) for row in rows]
        except DatabaseError as exc:
            raise RawArchiveUnavailable("raw archive metadata unavailable") from exc

    def status(self, tenant_id: UUID, session_id: UUID) -> RawArchiveStatus:
        try:
            rows = RawArchiveRecordRow.objects.using("session").filter(
                tenant_id=tenant_id, session_id=session_id
            )
            complete = rows.filter(complete=True, completed_at__isnull=False)
            aggregate = complete.aggregate(
                last_sequence=Max("sequence"),
                trimmed=Max("sequence", filter=Q(kind="context.trimmed")),
            )
            count = complete.count()
            pending_count = rows.filter(complete=False).count()
            limited_count = complete.exclude(integrity="complete").count()
            anomaly_rows = self.reconcile(tenant_id, session_id)
            anomalies = len(anomaly_rows)
            pending = pending_count > 0
            limited = limited_count > 0
            object_incomplete = pending or anomalies > 0
        except DatabaseError as exc:
            raise RawArchiveUnavailable("raw archive metadata unavailable") from exc
        return RawArchiveStatus(
            record_count=count,
            archive="not_declared"
            if not count
            else "incomplete"
            if pending or limited or anomalies
            else "complete",
            prompt_trimmed=aggregate["trimmed"] is not None,
            raw_missing=pending or limited or anomalies > 0 or not count,
            last_sequence=aggregate["last_sequence"],
            anomaly_count=anomalies,
            pending_count=pending_count,
            limited_count=limited_count,
            object_incomplete=object_incomplete,
            historical_limited=limited,
        )

    def reconcile(self, tenant_id: UUID, session_id: UUID) -> list[RawArchiveAnomaly]:
        rows = RawArchiveRecordRow.objects.using("session").filter(
            tenant_id=tenant_id, session_id=session_id
        )
        keys = {key for row in rows for key in (row.object_key, row.staging_key) if key}
        store = self._store()
        prefix = f"raw/{tenant_id}/{session_id}/"
        staging_prefix = f"raw-staging/{tenant_id}/{session_id}/"
        actual = set(store.list_keys(prefix)) | set(store.list_keys(staging_prefix))
        anomalies = [
            RawArchiveAnomaly("orphaned_staging_object", key, detail="no matching metadata")
            for key in sorted(actual - keys)
        ]
        for row in rows:
            if not row.complete:
                anomalies.append(
                    RawArchiveAnomaly(
                        "incomplete_metadata", row.object_key, row.id, "not completed"
                    )
                )
                continue
            if not row.object_key or row.object_key not in actual:
                anomalies.append(RawArchiveAnomaly("missing_final_object", row.object_key, row.id))
                continue
            raw = store.get(row.object_key)
            try:
                RawArchiveSerializer.verify(row.sha256, raw)
            except RawRecordIntegrityError as exc:
                anomalies.append(
                    RawArchiveAnomaly("hash_mismatch", row.object_key, row.id, str(exc))
                )
            if len(raw) != row.byte_length:
                anomalies.append(RawArchiveAnomaly("length_mismatch", row.object_key, row.id))
        return anomalies

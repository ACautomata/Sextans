from __future__ import annotations

from datetime import UTC, datetime

from application.archive.model import RawArchiveDraft

from adapter.db.archive.models import RawArchiveRecord
from adapter.db.archive.repository import DjangoRawArchiveRepository


class CollaborationArchive:
    """Fail-closed actor-scoped archive; payload identity is never supplied by a caller."""

    def append(self, scope, actor, kind: str, message_id: str, payload: dict) -> str:
        repository = DjangoRawArchiveRepository()
        existing = (
            RawArchiveRecord.objects.using("session")
            .filter(
                tenant_id=scope.tenant_id,
                session_id=scope.research_task_id,
                run_id=f"collaboration:{message_id}",
                kind=kind,
                complete=True,
            )
            .first()
        )
        if existing is not None:
            record = repository.get(scope.tenant_id, scope.research_task_id, existing.id)
            if record.actor_id != actor.id:
                raise ValueError("archive actor identity mismatch")
            return str(record.id)
        draft = RawArchiveDraft.create(
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            session_id=scope.research_task_id,
            run_id=f"collaboration:{message_id}",
            actor_kind=actor.kind,
            actor_id=actor.id,
            role=scope.role,
            kind=kind,
            payload=payload,
            now=datetime.now(UTC),
            correlation_id=message_id,
            causation_id=payload.get("causal_id"),
            references=tuple(payload.get("record_ref_ids", ())),
        )
        return str(repository.append(draft).id)

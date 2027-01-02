from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sextans.common import Uuid7

from adapter.db.session.models import TaskEventOutbox


class TeammateCancelRequests:
    """Queues at most one runtime cancel request per teammate run."""

    def queue(
        self,
        *,
        teammate_id: UUID,
        tenant_id: UUID,
        task_id: UUID,
        run_id: str | None,
        now: datetime,
    ) -> TaskEventOutbox | None:
        if run_id is None:
            return None
        outbox, _created = TaskEventOutbox.objects.using("session").get_or_create(
            idempotency_key=f"teammate-cancel:{teammate_id}:{run_id}",
            defaults={
                "id": Uuid7.new(),
                "tenant_id": tenant_id,
                "task_id": task_id,
                "event_type": "teammate.cancel.requested",
                "payload": {"teammate_id": str(teammate_id), "run_id": run_id},
                "created_at": now,
            },
        )
        return outbox

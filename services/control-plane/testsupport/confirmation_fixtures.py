from datetime import UTC, datetime
from uuid import UUID

from adapter.db.session.models import ReviewConfirmation, Session


class ConfirmationFixtures:
    @staticmethod
    def main(session_id: UUID, gate: str = "gate-1") -> ReviewConfirmation:
        task = Session.objects.using("session").get(id=session_id)
        assert task.run_state == "interrupted" and task.active_run_id
        now = datetime.now(UTC)
        return ReviewConfirmation.objects.using("session").create(
            tenant_id=task.tenant_id,
            session_id=task.id,
            user_id=task.user_id,
            interrupt_id=gate,
            run_id=task.active_run_id,
            created_at=now,
            updated_at=now,
        )


confirmations = ConfirmationFixtures()

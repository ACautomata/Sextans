from __future__ import annotations

from application.audit.use_case import PurgeAuditLogs
from config.celery import app
from django.conf import settings

from adapter.db.repositories import DjangoAuditRepository
from adapter.events.outbox_relay import OutboxRelay


# Celery task entry points are module-level callables required by the framework.
@app.task(name="adapter.tasks.purge_audit_logs")
def purge_audit_logs(days: int | None = None) -> int:
    """Delete audit entries older than the retention window (defaults to settings)."""
    retention_days = days if days is not None else settings.AUDIT_RETENTION_DAYS
    return PurgeAuditLogs(DjangoAuditRepository()).execute(retention_days)


@app.task(name="adapter.tasks.relay_outbox_once")
def relay_outbox_once() -> int:
    """Publish one batch of pending outbox events to Redis Streams."""
    return OutboxRelay().poll_once()

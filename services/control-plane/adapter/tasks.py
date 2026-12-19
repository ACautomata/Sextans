from __future__ import annotations

from typing import Any

from application.audit.use_case import PurgeAuditLogs
from celery.signals import worker_process_shutdown, worker_shutdown
from config.celery import app
from django.conf import settings

from adapter.db.repositories import DjangoAuditRepository
from adapter.events.outbox_relay import OutboxRelay
from adapter.runtime.client import HttpAgentRuntimeGateway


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


class WorkerShutdownHooks:
    """Releases process-wide adapter resources when a Celery worker exits."""

    @staticmethod
    def close_runtime_client(**_kwargs: Any) -> None:
        HttpAgentRuntimeGateway.close_shared_client()


worker_shutdown.connect(WorkerShutdownHooks.close_runtime_client)
worker_process_shutdown.connect(WorkerShutdownHooks.close_runtime_client)

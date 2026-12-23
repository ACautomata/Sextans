from __future__ import annotations

from typing import Any

from application.audit.use_case import PurgeAuditLogs
from celery.signals import worker_process_shutdown, worker_shutdown
from config.celery import app
from django.conf import settings

from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoAuditRepository
from adapter.events.outbox_relay import OutboxRelay
from adapter.events.task_events import TaskEventOutboxRelay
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


@app.task(name="adapter.tasks.relay_task_events_once")
def relay_task_events_once() -> int:
    return TaskEventOutboxRelay().poll_once()


@app.task(name="adapter.tasks.dispatch_research_task_events_once")
def dispatch_research_task_events_once() -> int:
    from application.collaboration.dispatch import DispatchTeammateRuns
    from application.events.use_case import DispatchTaskEvents, RelayTaskRuns

    from adapter.db.collaboration_dispatch import DjangoTeammateDispatcher
    from adapter.runtime.client import HttpAgentRuntimeGateway

    runtime = HttpAgentRuntimeGateway()
    DispatchTeammateRuns(DjangoTeammateDispatcher(), runtime).execute()
    RelayTaskRuns(DjangoEventRepository()).execute(runtime)
    count = 0
    for task_id in DjangoEventRepository().tasks_with_received_events():
        DispatchTaskEvents(DjangoEventRepository(), runtime).execute(task_id)
        count += 1
    return count

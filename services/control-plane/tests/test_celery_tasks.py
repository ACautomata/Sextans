from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.repositories import DjangoAuditRepository
from adapter.runtime import client as client_module
from adapter.runtime.client import HttpAgentRuntimeGateway
from adapter.tasks import purge_audit_logs, relay_outbox_once
from application.audit.model import AuditAction
from application.audit.use_case import AuditRecorder
from celery.signals import worker_process_shutdown, worker_shutdown
from config.celery import app
from django.conf import settings
from django.test import override_settings


class FakeRelay:
    def __init__(self) -> None:
        self.calls = 0

    def poll_once(self) -> int:
        self.calls += 1
        return 3


class FakeHttpClient:
    """Captures httpx client instances created by the shared runtime gateway."""

    def __init__(self, created: list, *, timeout=None) -> None:
        self.timeout = timeout
        self.closed = False
        created.append(self)

    def close(self) -> None:
        self.closed = True


class TestCeleryTasks:
    def test_celery_app_uses_redis_broker_and_registers_task_module(self) -> None:
        assert app.conf.broker_url == settings.CELERY_BROKER_URL
        assert app.conf.broker_url.startswith("redis://")
        assert "adapter.tasks" in app.conf.include
        assert "adapter.tasks.purge_audit_logs" in app.tasks
        assert "adapter.tasks.relay_outbox_once" in app.tasks
        schedule = settings.CELERY_BEAT_SCHEDULE
        assert schedule["purge-audit-logs-daily"]["task"] == "adapter.tasks.purge_audit_logs"
        assert schedule["relay-outbox-periodic"]["task"] == "adapter.tasks.relay_outbox_once"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_purge_audit_logs_task_runs_without_worker(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        now = datetime.now(UTC)
        tenant_id = uuid4()
        old = recorder.record(
            tenant_id=tenant_id,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
            now=now - timedelta(days=200),
        )
        recent = recorder.record(
            tenant_id=tenant_id,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
            now=now - timedelta(days=1),
        )

        with override_settings(AUDIT_RETENTION_DAYS=180):
            result = purge_audit_logs.apply().get()

        assert result == 1
        remaining = {entry.id for entry in repo.list_for_tenant(tenant_id)}
        assert old.id not in remaining
        assert recent.id in remaining

    @pytest.mark.django_db(databases=["default", "session"])
    def test_purge_audit_logs_task_accepts_explicit_days(self) -> None:
        repo = DjangoAuditRepository()
        recorder = AuditRecorder(repo)
        tenant_id = uuid4()
        old = recorder.record(
            tenant_id=tenant_id,
            actor_id=uuid4(),
            action=AuditAction.LOGIN,
            now=datetime.now(UTC) - timedelta(days=40),
        )
        assert purge_audit_logs.apply(args=(30,)).get() == 1
        assert old.id not in {entry.id for entry in repo.list_for_tenant(tenant_id)}

    def test_relay_outbox_once_task_delegates_to_relay(self) -> None:
        relay = FakeRelay()
        with patch("adapter.tasks.OutboxRelay", return_value=relay):
            assert relay_outbox_once.apply().get() == 3
        assert relay.calls == 1

    def test_celery_worker_shutdown_closes_shared_runtime_http_client(self, monkeypatch) -> None:
        created: list[FakeHttpClient] = []

        HttpAgentRuntimeGateway.close_shared_client()
        monkeypatch.setattr(client_module.httpx, "Client", partial(FakeHttpClient, created))
        try:
            HttpAgentRuntimeGateway.shared_client()
            assert len(created) == 1
            assert created[0].closed is False

            worker_shutdown.send(sender=None)
            assert created[0].closed is True

            HttpAgentRuntimeGateway.shared_client()
            assert len(created) == 2
            worker_process_shutdown.send(sender=None)
            assert created[1].closed is True
        finally:
            HttpAgentRuntimeGateway.close_shared_client()

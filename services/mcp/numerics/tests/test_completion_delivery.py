from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from http_harness import LiveHttpServer
from numerics.adapter.http.events import ControlPlaneEventPublisher
from numerics.application.solving.model import (
    ERROR_INFRASTRUCTURE,
    ERROR_TIMEOUT,
    CompletionEvent,
    EffectiveResources,
    NumericalRun,
    RunLifecycle,
    RunStatus,
)
from numerics.application.solving.use_case import DeliveryCoordinator, DeliveryPolicy
from pg_support import cluster
from sextans.common import InternalToken
from solving_fakes import InMemoryRunRepository
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

SECRET = "delivery-intake-jwt-secret-0123456789abcdef0123456789"
REPO_ROOT = Path(__file__).resolve().parents[4]
CP_ROOT = REPO_ROOT / "services" / "control-plane"

DJANGO_INTAKE_SERVER_SCRIPT = """
import os
import sys
from datetime import UTC, datetime

import psycopg
import django
from django.core.management import call_command

port = int(sys.argv[1])
session_id = sys.argv[2]
tenant_id = sys.argv[3]
user_id = sys.argv[4]

with psycopg.connect(
    host=os.environ["POSTGRES_HOST"],
    port=int(os.environ["POSTGRES_PORT"]),
    dbname=os.environ["POSTGRES_DB"],
    user=os.environ["POSTGRES_USER"],
    password=os.environ["POSTGRES_PASSWORD"],
    autocommit=True,
) as conn:
    conn.execute("CREATE SCHEMA IF NOT EXISTS identity")
    conn.execute("CREATE SCHEMA IF NOT EXISTS session")

django.setup()
call_command("migrate", database="default", verbosity=0, interactive=False)
call_command("migrate", database="session", verbosity=0, interactive=False)

from adapter.db.session.models import Session

Session.objects.using("session").get_or_create(
    id=session_id,
    defaults={
        "tenant_id": tenant_id,
        "user_id": user_id,
        "kind": "research_task",
        "status": "active",
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    },
)

import uvicorn
from config.asgi import application

config = uvicorn.Config(application, host="127.0.0.1", port=port, log_level="error")
server = uvicorn.Server(config)
server.run()
"""


class FlakyPublisher:
    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls: list[CompletionEvent] = []

    async def publish(self, event: CompletionEvent) -> None:
        self.calls.append(event)
        if len(self.calls) <= self.fail_times:
            raise ConnectionError("connection refused")


class CompletedRunFactory:
    def build(
        self,
        detached: bool = True,
        status: RunStatus = RunStatus.SUCCEEDED,
        error_kind: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> NumericalRun:
        lifecycle = RunLifecycle()
        now = datetime.now(UTC)
        run = NumericalRun(
            id=str(uuid4()),
            operation_id=f"op-{uuid4().hex[:8]}",
            tenant_id=tenant_id or str(uuid4()),
            session_id=session_id or str(uuid4()),
            user_id=user_id or str(uuid4()),
            actor_kind=actor_kind,
            actor_id=actor_id,
            tool_call_id=f"tc-{uuid4().hex[:8]}",
            code="print(1)",
            code_sha256="a" * 64,
            params={"p": 1},
            params_sha256="b" * 64,
            request_hash="c" * 64,
            requested_resources={},
            resources=EffectiveResources(1.0, 1024, 60),
            walltime_seconds=60,
            detached=detached,
            metrics={"v": 1.0} if status == RunStatus.SUCCEEDED else None,
        )
        return lifecycle.complete_terminal(
            run,
            status,
            now,
            exit_code=0 if status == RunStatus.SUCCEEDED else 1,
            error_kind=error_kind
            or (None if status == RunStatus.SUCCEEDED else ERROR_TIMEOUT),
            result={"value": 1} if status == RunStatus.SUCCEEDED else None,
            metrics={"v": 1.0} if status == RunStatus.SUCCEEDED else None,
        )


completed_factory = CompletedRunFactory()


class TestDeliveryCoordinator:
    async def test_failed_delivery_retries_with_fixed_event_id_and_backoff(self) -> None:
        run = completed_factory.build(detached=True)
        assert run.completion_event_id is not None
        repo = InMemoryRunRepository()
        await repo.insert_idempotent(run)
        publisher = FlakyPublisher(fail_times=2)
        policy = DeliveryPolicy(
            base_backoff_seconds=2.0, max_backoff_seconds=30.0, batch_limit=50
        )
        coordinator = DeliveryCoordinator(repo, publisher, policy=policy)

        t0 = datetime.now(UTC)
        delivered_first = await coordinator.dispatch_once(t0)
        assert delivered_first == 0
        after_first = await repo.get_by_id(run.id)
        assert after_first is not None
        assert after_first.delivery_attempts == 1
        assert after_first.completion_delivered_at is None
        assert after_first.last_delivery_error
        assert after_first.next_delivery_at is not None
        expected_next = t0 + timedelta(seconds=2.0)
        assert abs((after_first.next_delivery_at - expected_next).total_seconds()) < 0.5

        not_due = await coordinator.dispatch_once(t0 + timedelta(seconds=0.5))
        assert not_due == 0
        assert len(publisher.calls) == 1

        t1 = (after_first.next_delivery_at or t0) + timedelta(milliseconds=10)
        await coordinator.dispatch_once(t1)
        after_second = await repo.get_by_id(run.id)
        assert after_second is not None and after_second.delivery_attempts == 2
        assert (
            abs(
                (
                    (after_second.next_delivery_at or t1)
                    - (t1 + timedelta(seconds=4))
                ).total_seconds()
            )
            < 0.5
        )

        fresh_publisher = FlakyPublisher(fail_times=0)
        restarted = DeliveryCoordinator(repo, fresh_publisher, policy=policy)
        done = await restarted.dispatch_once(t1 + timedelta(seconds=5))
        assert done == 1
        final = await repo.get_by_id(run.id)
        assert final is not None and final.completion_delivered_at is not None

        event_ids = {call.event_id for call in publisher.calls}
        assert event_ids == {run.completion_event_id}
        assert fresh_publisher.calls[0].event_id == run.completion_event_id

        again = await restarted.dispatch_once(t1 + timedelta(hours=1))
        assert again == 0
        assert len(fresh_publisher.calls) == 1

    async def test_backoff_capped_and_event_type_mapping(self) -> None:
        coordinator = DeliveryCoordinator(
            InMemoryRunRepository(),
            FlakyPublisher(),
            policy=DeliveryPolicy(base_backoff_seconds=1.0, max_backoff_seconds=30.0),
        )
        assert coordinator.backoff_seconds(0) == 1.0
        assert coordinator.backoff_seconds(1) == 2.0
        assert coordinator.backoff_seconds(4) == 16.0
        assert coordinator.backoff_seconds(20) == 30.0

        timeout_run = completed_factory.build(
            detached=True, status=RunStatus.TIMEOUT, error_kind="timeout"
        )
        ev = coordinator.build_event(timeout_run)
        assert ev.event_type == "mcp.operation.completed"
        assert ev.output is not None and ev.error is None
        assert ev.output["run_status"] == "timeout"
        assert "pending" not in ev.output
        assert ev.output["mcp_server"] == "numerics"

        infra_run = completed_factory.build(
            detached=True,
            status=RunStatus.FAILED,
            error_kind=ERROR_INFRASTRUCTURE,
        )
        ev2 = coordinator.build_event(infra_run)
        assert ev2.event_type == "mcp.operation.failed"
        assert ev2.error is not None

    def test_never_uses_redis_event_stream(self) -> None:
        events_src = (
            REPO_ROOT
            / "services/mcp/numerics/src/numerics/adapter/http/events.py"
        ).read_text(encoding="utf-8")
        use_case_src = (
            REPO_ROOT
            / "services/mcp/numerics/src/numerics/application/solving/use_case.py"
        ).read_text(encoding="utf-8")
        assert "research-task:events" not in events_src
        assert "research-task:events" not in use_case_src
        assert "redis" not in events_src.lower()


class RecordingIntakeReceiver:
    def __init__(
        self, statuses: list[int], received: list[tuple[str, dict[str, Any]]]
    ) -> None:
        self._statuses = statuses
        self._received = received

    async def receive(self, request: Request) -> JSONResponse:
        body = await request.json()
        self._received.append((request.headers.get("Authorization", ""), body))
        code = self._statuses.pop(0) if self._statuses else 202
        return JSONResponse(
            {
                "receipt": {
                    "event_id": body["event_id"],
                    "research_task_id": body["research_task_id"],
                    "sequence": 1,
                    "duplicate": False,
                }
            },
            status_code=code,
        )


class TestControlPlanePublisherHttp:
    async def test_retries_500_until_202_and_sends_exact_envelope_and_token(self) -> None:
        received: list[tuple[str, dict[str, Any]]] = []
        statuses = [500, 503, 202]

        recv = RecordingIntakeReceiver(statuses, received)
        app = Starlette(
            routes=[
                Route(
                    "/internal/research-tasks/{task_id}/events",
                    recv.receive,
                    methods=["POST"],
                )
            ]
        )
        server = LiveHttpServer(app)
        await server.start()
        try:
            run = completed_factory.build(detached=True)
            repo = InMemoryRunRepository()
            await repo.insert_idempotent(run)
            publisher = ControlPlaneEventPublisher(
                server.base_url, SECRET, timeout_seconds=5.0
            )
            coordinator = DeliveryCoordinator(
                repo,
                publisher,
                policy=DeliveryPolicy(
                    base_backoff_seconds=0.01, max_backoff_seconds=0.05
                ),
            )
            now = datetime.now(UTC)
            assert await coordinator.dispatch_once(now) == 0
            saved = await repo.get_by_id(run.id)
            assert saved is not None and saved.next_delivery_at is not None
            assert (
                await coordinator.dispatch_once(now + timedelta(seconds=1)) == 0
            )
            assert (
                await coordinator.dispatch_once(now + timedelta(seconds=2)) == 1
            )
            assert len(received) == 3

            auth, body = received[-1]
            assert body["event_id"] == run.completion_event_id
            assert UUID(body["research_task_id"]) == UUID(run.session_id)
            assert body["type"] == "mcp.operation.completed"
            assert body["correlation_id"] == run.tool_call_id
            assert body["actor"] == {"kind": "main_assistant", "id": "main"}
            assert body["payload"]["operation_id"] == run.operation_id
            assert body["payload"]["tool_call_id"] == run.tool_call_id
            assert body["payload"]["tool_name"] == "solve_model"
            assert body["payload"]["run_id"] == run.id
            assert body["payload"]["error"] is None
            assert body["payload"]["output"]["run_status"] == "succeeded"
            assert "pending" not in body["payload"]["output"]

            claims = InternalToken.verify(
                auth.removeprefix("Bearer "),
                secret=SECRET,
                required_scope="research_task:event",
            )
            assert claims["user_id"] == run.user_id
            assert claims["tenant_id"] == run.tenant_id
            assert claims["session_id"] == run.session_id
            assert claims["request_id"] == run.completion_event_id
            assert claims["actor_kind"] == "main_assistant"
            assert claims["actor_id"] == "main"
        finally:
            await server.stop()


class DjangoIntakeServer:
    """Spawns a real Django ASGI control plane on a fresh private Postgres DB."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[str] | None = None
        self.base_url = ""
        self.db_name = ""
        self.db_host = ""
        self.db_port = 0

    async def start(
        self, session_id: str, tenant_id: str, user_id: str
    ) -> DjangoIntakeServer:
        if not cluster.ensure_started() or cluster._admin_base_dsn is None:
            pytest.skip("PostgreSQL unavailable for control-plane intake test")
        self.db_name = f"cp_intake_{os.getpid()}_{uuid4().hex[:8]}"
        self.db_host = cluster._host
        self.db_port = cluster._port
        conn = await psycopg.AsyncConnection.connect(
            cluster._admin_base_dsn, autocommit=True
        )
        async with conn:
            await conn.execute(f'CREATE DATABASE "{self.db_name}"')

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])

        pythonpath = os.pathsep.join(
            [
                str(CP_ROOT),
                str(REPO_ROOT / "packages/contracts/src"),
                str(REPO_ROOT / "packages/common/src"),
                os.environ.get("PYTHONPATH", ""),
            ]
        )
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_DEBUG": "true",
            "DJANGO_SECRET_KEY": SECRET,
            "INTERNAL_JWT_SECRET": SECRET,
            "POSTGRES_HOST": cluster._host,
            "POSTGRES_PORT": str(cluster._port),
            "POSTGRES_DB": self.db_name,
            "POSTGRES_USER": cluster._user,
            "POSTGRES_PASSWORD": str(cluster._password or ""),
            "REDIS_URL": os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
            "PYTHONPATH": pythonpath,
        }
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                DJANGO_INTAKE_SERVER_SCRIPT,
                str(port),
                session_id,
                tenant_id,
                user_id,
            ],
            cwd=str(CP_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.base_url = f"http://127.0.0.1:{port}"
        deadline = asyncio.get_running_loop().time() + 120.0
        async with httpx.AsyncClient(timeout=2.0) as probe:
            while asyncio.get_running_loop().time() < deadline:
                if self.proc.poll() is not None:
                    out, err = self.proc.communicate(timeout=5)
                    pytest.fail(
                        f"control plane server exited early:\n"
                        f"{out[-3000:]}\n{err[-6000:]}"
                    )
                try:
                    await probe.post(
                        f"{self.base_url}/internal/research-tasks/{session_id}/events",
                        json={},
                    )
                    return self
                except httpx.HTTPError:
                    await asyncio.sleep(0.5)
        pytest.fail("control plane server did not become ready")
        return self

    async def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.db_name and cluster._admin_base_dsn:
            conn = await psycopg.AsyncConnection.connect(
                cluster._admin_base_dsn, autocommit=True
            )
            async with conn:
                await conn.execute(
                    f'DROP DATABASE IF EXISTS "{self.db_name}" WITH (FORCE)'
                )


class TestRealControlPlaneEventIntake:
    async def test_delivery_to_real_django_intake_dedup_and_identity_checks(self) -> None:
        session_id = str(uuid4())
        tenant_id = str(uuid4())
        user_id = str(uuid4())
        server = DjangoIntakeServer()
        await server.start(session_id, tenant_id, user_id)
        try:
            run = completed_factory.build(
                detached=True,
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
                actor_kind="main_assistant",
                actor_id="main",
            )
            repo = InMemoryRunRepository()
            await repo.insert_idempotent(run)
            publisher = ControlPlaneEventPublisher(
                server.base_url, SECRET, timeout_seconds=10.0
            )
            coordinator = DeliveryCoordinator(repo, publisher)
            delivered = await coordinator.dispatch_once()
            assert delivered == 1
            saved = await repo.get_by_id(run.id)
            assert saved is not None and saved.completion_delivered_at is not None

            event = coordinator.build_event(run)
            token = self._event_token(
                tenant_id, user_id, session_id, str(event.event_id)
            )
            envelope = publisher._envelope(event).model_dump(mode="json")
            url = f"{server.base_url}/internal/research-tasks/{session_id}/events"
            async with httpx.AsyncClient(timeout=10.0) as http:
                repeat = await http.post(
                    url,
                    json=envelope,
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert repeat.status_code == 202
                assert repeat.json()["receipt"]["duplicate"] is True

                wrong_user = await http.post(
                    url,
                    json=envelope,
                    headers={
                        "Authorization": "Bearer "
                        + self._event_token(
                            tenant_id, str(uuid4()), session_id, str(uuid4())
                        )
                    },
                )
                assert wrong_user.status_code == 403

                actor_tok = InternalToken.issue(
                    secret=SECRET,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    request_id=str(uuid4()),
                    scope="research_task:event",
                    ttl_seconds=120,
                    actor_kind="mcp",
                    actor_id="main",
                    session_id=session_id,
                )
                actor_mismatch = await http.post(
                    url,
                    json=envelope,
                    headers={"Authorization": f"Bearer {actor_tok}"},
                )
                assert actor_mismatch.status_code == 403

                user_jwt = InternalToken.issue(
                    secret=SECRET,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    request_id=str(uuid4()),
                    scope="mcp:numerics",
                    ttl_seconds=120,
                    session_id=session_id,
                )
                wrong_scope = await http.post(
                    url,
                    json=envelope,
                    headers={"Authorization": f"Bearer {user_jwt}"},
                )
                assert wrong_scope.status_code == 401

            conn = await psycopg.AsyncConnection.connect(
                host=server.db_host,
                port=server.db_port,
                dbname=server.db_name,
                user=cluster._user,
                password=str(cluster._password or ""),
            )
            async with conn:
                cur = await conn.execute(
                    "SELECT count(*) FROM session.event_inbox WHERE event_id = %s",
                    (str(run.completion_event_id),),
                )
                inbox_row = await cur.fetchone()
                assert inbox_row is not None and inbox_row[0] == 1
                cur_ev = await conn.execute(
                    "SELECT event_type, payload FROM session.task_event WHERE event_id = %s",
                    (str(run.completion_event_id),),
                )
                ev_row = await cur_ev.fetchone()
                assert ev_row is not None
                assert ev_row[0] == "mcp.operation.completed"
                assert ev_row[1]["tool_call_id"] == run.tool_call_id
                assert ev_row[1]["operation_id"] == run.operation_id
                assert ev_row[1]["output"]["run_status"] == "succeeded"
        finally:
            await server.stop()

    @staticmethod
    def _event_token(
        tenant_id: str, user_id: str, session_id: str, request_id: str
    ) -> str:
        return InternalToken.issue(
            secret=SECRET,
            tenant_id=tenant_id,
            user_id=user_id,
            request_id=request_id,
            scope="research_task:event",
            ttl_seconds=120,
            actor_kind="main_assistant",
            actor_id="main",
            session_id=session_id,
        )

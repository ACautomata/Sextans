from __future__ import annotations

import asyncio
import atexit
import copy
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
import redis
import uvicorn
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.domain.mcp_validation import McpValidationAuthorizer
from adapter.events.consumer import EventConsumer
from application.artifact.model import InvalidArtifactInput
from application.artifact.use_case import RecordArtifact
from application.artifact.validation import AuthoritativeArtifactValidation
from django.conf import settings
from django.test import override_settings
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from planning.config import Settings as PlanningSettings
from planning.main import PlanningApplication
from psycopg.sql import SQL, Identifier, Literal
from sextans.common import InternalToken
from sextans.contracts import (
    SSEEvent,
    SSEEventType,
    SubmitExperimentPlanningReportOutput,
    ToolResultEnvelope,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PLANNING_ROOT = REPO_ROOT / "services" / "mcp" / "planning"
PLANNING_SECRET = "planning-authoritative-itest-secret-0123456789"
ROLE_PASSWORD = "planning_cp_itest_password"
DOMAIN = "experiment_planning_report"


@dataclass(frozen=True)
class PlanningWorkspace:
    tenant_id: UUID
    session_id: UUID
    user_id: UUID
    base_url: str

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    def token(self) -> str:
        return InternalToken.issue(
            secret=PLANNING_SECRET,
            tenant_id=str(self.tenant_id),
            user_id=str(self.user_id),
            request_id=uuid4().hex,
            scope="mcp:planning",
            role="researcher",
            session_id=str(self.session_id),
        )

    @staticmethod
    def report_payload() -> dict[str, Any]:
        return {
            "goal": "在催化温度 300.5 K 下提高目标产物收率并保持稳定区间",
            "model_rationale": (
                "基于热力学稳定模型拟合结果，目标与约束来自用户给定。"
            ),
            "parameters": {"temp_k": 300.5},
            "quoted_metrics": [
                {
                    "name": "目标产物收率",
                    "metric_key": "yield_rate",
                    "value": 1.25,
                    "unit": "1",
                }
            ],
            "objective_constraints": [
                {
                    "name": "目标产物收率下限",
                    "metric_key": "yield_rate",
                    "target": 1.2,
                    "tolerance": 0.1,
                }
            ],
            "exploratory_notes": "",
            "sections": [
                {
                    "key": "background",
                    "title": "研究背景与假设",
                    "content": "围绕用户给定的收率目标建立热力学近似模型。",
                },
                {
                    "key": "procedure",
                    "title": "后续实验安排",
                    "content": "在 300.5 K 恒温条件下开展三组平行验证实验并记录收率。",
                },
            ],
        }


class PlanningLiveServer:
    def __init__(self, app: Any) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> None:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        config = uvicorn.Config(self._app, log_level="error", lifespan="on")
        self._server = uvicorn.Server(config)
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._serve, args=(sock,), daemon=True)
        self._thread.start()
        for _ in range(500):
            if self._server.started:
                return
            time.sleep(0.01)
        raise RuntimeError("planning test server did not start")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=15)

    def _serve(self, sock: socket.socket) -> None:
        assert self._server is not None
        asyncio.run(self._server.serve(sockets=[sock]))


class PlanningSchemaProvisioner:
    def __init__(self) -> None:
        self._prepared = False
        self._planning_db = ""

    def _admin_dsn(self) -> str:
        cfg = settings.DATABASES["default"]
        return (
            f"host={cfg['HOST']} port={cfg['PORT']} dbname=postgres "
            f"user={cfg['USER']} password={cfg['PASSWORD']}"
        )

    def ensure(self) -> None:
        if self._prepared:
            return
        cfg = settings.DATABASES["default"]
        assert cfg["HOST"] in ("127.0.0.1", "localhost")
        assert int(cfg["PORT"]) != 5432, "tests must never use the shared 5432 PostgreSQL"
        self._planning_db = f"{cfg['NAME']}_planning"
        with psycopg.connect(self._admin_dsn(), autocommit=True) as conn:
            conn.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning') THEN
                        CREATE ROLE mcp_planning NOINHERIT LOGIN;
                    END IF;
                END $$;
                """
            )
            conn.execute(
                SQL("ALTER ROLE mcp_planning WITH LOGIN NOINHERIT PASSWORD {}").format(
                    Literal(ROLE_PASSWORD)
                )
            )
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (self._planning_db,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    SQL("CREATE DATABASE {} OWNER {}").format(
                        Identifier(self._planning_db), Identifier("mcp_planning")
                    )
                )
            conn.execute(
                SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(
                    Identifier(self._planning_db)
                )
            )
            conn.execute(
                SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    Identifier(self._planning_db), Identifier("mcp_planning")
                )
            )
        env = {
            **os.environ,
            "DATABASE_URL": self.owner_url(),
            "PLANNING_DATABASE_URL": self.owner_url(),
            "INTERNAL_JWT_SECRET": PLANNING_SECRET,
        }
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(PLANNING_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"planning alembic upgrade failed:\n{result.stderr}")
        self._prepared = True

    def owner_url(self) -> str:
        cfg = settings.DATABASES["default"]
        return (
            f"postgresql://mcp_planning:{ROLE_PASSWORD}@"
            f"{cfg['HOST']}:{cfg['PORT']}/{self._planning_db}"
        )

    def cleanup(self) -> None:
        if not self._planning_db:
            return
        try:
            with psycopg.connect(self._admin_dsn(), autocommit=True) as conn:
                conn.execute(
                    SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        Identifier(self._planning_db)
                    )
                )
        except Exception:
            pass
        self._planning_db = ""


provisioner = PlanningSchemaProvisioner()
atexit.register(provisioner.cleanup)


class TestPlanningArtifactReadback:
    @pytest.fixture(autouse=True)
    def prepare_planning_schema(self) -> None:
        provisioner.ensure()

    @staticmethod
    def admin_dsn() -> str:
        cfg = settings.DATABASES["default"]
        return (
            f"host={cfg['HOST']} port={cfg['PORT']} dbname={cfg['NAME']} "
            f"user={cfg['USER']} password={cfg['PASSWORD']}"
        )

    def make_workspace(self, base_url: str) -> PlanningWorkspace:
        tenant_id, session_id, user_id = uuid4(), uuid4(), uuid4()
        with psycopg.connect(self.admin_dsn()) as conn:
            conn.execute(
                "INSERT INTO session.session (id, tenant_id, user_id, kind, status, "
                "review_mode, run_state, depth, waiting_for, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'research_task', 'active', 'auto', 'idle', 0, "
                "'[]'::jsonb, now(), now())",
                (str(session_id), str(tenant_id), str(user_id)),
            )
        return PlanningWorkspace(
            tenant_id=tenant_id,
            session_id=session_id,
            user_id=user_id,
            base_url=base_url,
        )

    def start_live_planning(self) -> PlanningLiveServer:
        live = PlanningLiveServer(
            PlanningApplication(
                PlanningSettings(
                    database_url=provisioner.owner_url(),
                    internal_jwt_secret=PLANNING_SECRET,
                    required_scope="mcp:planning",
                )
            ).app
        )
        live.start()
        return live

    def submit_report(
        self, ws: PlanningWorkspace, report: dict[str, Any], operation_id: str | None = None
    ) -> tuple[SubmitExperimentPlanningReportOutput, dict[str, Any]]:
        async def call() -> Any:
            transport = StreamableHttpTransport(
                ws.mcp_url, headers={"Authorization": f"Bearer {ws.token()}"}
            )
            async with Client(transport) as client:
                return await client.call_tool(
                    "submit_experiment_planning_report",
                    {"report": report, "operation_id": operation_id},
                )

        result = asyncio.run(call())
        assert result.is_error is False
        envelope = ToolResultEnvelope.model_validate(result.structured_content)
        assert envelope.declarations == []
        assert "sextans" not in (result.meta or {})
        return (
            SubmitExperimentPlanningReportOutput.model_validate(envelope.data),
            envelope.data,
        )

    def make_event(
        self, ws: PlanningWorkspace, data: dict[str, Any], **overrides: Any
    ) -> SSEEvent:
        event_data: dict[str, Any] = {
            "schema_version": data.get("schema_version", "1"),
            "tenant_id": str(ws.tenant_id),
            "artifact_id": data["artifact_id"],
            "artifact_type": DOMAIN,
            "title": data["title"],
            "summary": data["summary"],
            "payload": copy.deepcopy(data["payload"]),
            "refs": list(data.get("refs", [])),
            "supersedes_artifact_id": data.get("supersedes_artifact_id"),
            "revision": data.get("revision", 1),
            "tool_call_id": "tc-submit-1",
            "validation_state": data["validation_state"],
            "validation": copy.deepcopy(data["validation"]),
        }
        event_data.update(overrides)
        return SSEEvent(
            id=f"evt-{uuid4().hex}",
            type=SSEEventType.ARTIFACT_CREATED,
            session_id=str(ws.session_id),
            data=event_data,
            created_at=datetime.now(UTC),
        )

    def make_consumer(self, label: str) -> tuple[EventConsumer, str, str]:
        client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
        registry = f"test:planning-artifacts:{label}:{uuid4().hex}"
        consumer = EventConsumer(
            client=client,
            group=f"group-{uuid4().hex[:8]}",
            claim_idle_ms=0,
            registry_key=registry,
            dead_letter_stream=f"{registry}:dead",
        )
        return consumer, registry, f"{registry}:dead"

    @staticmethod
    def cleanup_consumer(
        consumer: EventConsumer, registry: str, dl: str, streams: list[str]
    ) -> None:
        client = consumer.redis_client
        if streams:
            client.zrem(registry, *streams)
        for stream in streams:
            client.delete(stream)
        client.delete(dl, registry)
        client.close()

    def settings_overrides(self, ws: PlanningWorkspace) -> Any:
        return override_settings(
            INTERNAL_JWT_SECRET=PLANNING_SECRET,
            MCP_PLANNING_URL=ws.mcp_url,
            MCP_PLANNING_SCOPE="mcp:planning",
        )

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_real_submit_plain_card_via_consumer_readback_persists_unverified_pending_review(
        self,
    ) -> None:
        live = self.start_live_planning()
        try:
            ws = self.make_workspace(live.base_url)
            with psycopg.connect(self.admin_dsn()) as conn:
                tool_calls = conn.execute(
                    "SELECT count(*) FROM session.tool_call WHERE session_id = %s",
                    (str(ws.session_id),),
                ).fetchone()[0]
            assert tool_calls == 0

            out, data = self.submit_report(ws, ws.report_payload(), operation_id="op-cp-pass-1")
            assert out.published is True and out.artifact_card is not None
            card = out.artifact_card
            assert card.validation is None
            assert card.validation_state.value == "unverified"
            assert str(card.artifact_id) == out.report_id
            assert data["artifact_card"]["validation"] is None

            published = {
                "artifact_id": data["artifact_card"]["artifact_id"],
                "title": data["artifact_card"]["title"],
                "summary": data["artifact_card"]["summary"],
                "payload": data["artifact_card"]["payload"],
                "refs": [data["artifact_card"]["artifact_id"]],
                "revision": 1,
                "validation_state": "unverified",
                "validation": None,
            }
            event = self.make_event(ws, published)

            consumer, registry, dl = self.make_consumer("pass")
            stream = f"session:{ws.session_id}:events"
            try:
                with self.settings_overrides(ws):
                    consumer.redis_client.xadd(stream, {"event": event.model_dump_json()})
                    consumer.redis_client.zadd(registry, {stream: time.time() + 3600})
                    assert consumer.poll_once(block_ms=0) == 1

                    row = ArtifactRow.objects.using("session").get(
                        id=UUID(published["artifact_id"])
                    )
                    assert row.artifact_type == DOMAIN
                    assert row.status == "pending_review"
                    assert row.validation_state == "unverified"
                    assert row.validation_report is None
                    assert row.session_id == ws.session_id
                    assert row.tenant_id == ws.tenant_id
                    assert row.revision == 1
                    assert row.title == published["title"]
                    assert row.summary == published["summary"]
                    assert row.refs == published["refs"]
                    assert row.payload == ws.report_payload()

                    consumer.redis_client.xadd(stream, {"event": event.model_dump_json()})
                    assert consumer.poll_once(block_ms=0) == 1
                    assert ArtifactRow.objects.using("session").filter(id=row.id).count() == 1
            finally:
                self.cleanup_consumer(consumer, registry, dl, [stream])
        finally:
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_record_artifact_planning_report_skips_authoritative_validation(self) -> None:
        live = self.start_live_planning()
        try:
            ws = self.make_workspace(live.base_url)
            out, data = self.submit_report(ws, ws.report_payload(), "op-cp-direct")
            assert out.artifact_card is not None
            base_card = data["artifact_card"]

            unreachable = override_settings(
                INTERNAL_JWT_SECRET=PLANNING_SECRET,
                MCP_PLANNING_URL="http://127.0.0.1:1/mcp",
                MCP_PLANNING_SCOPE="mcp:planning",
            )
            with unreachable:
                artifact = RecordArtifact(
                    DjangoArtifactRepository(),
                    DjangoSessionRepository(),
                    validation=AuthoritativeArtifactValidation(McpValidationAuthorizer()),
                ).execute(
                    tenant_id=ws.tenant_id,
                    session_id=ws.session_id,
                    artifact_id=UUID(base_card["artifact_id"]),
                    artifact_type=DOMAIN,
                    title=base_card["title"],
                    summary=base_card["summary"],
                    payload=base_card["payload"],
                    refs=[base_card["artifact_id"]],
                    card=base_card,
                )
            assert artifact.validation_state == "unverified"
            assert artifact.validation_report is None
            assert artifact.payload == ws.report_payload()

            other_id = uuid4()
            with pytest.raises(InvalidArtifactInput):
                RecordArtifact(
                    DjangoArtifactRepository(),
                    DjangoSessionRepository(),
                ).execute(
                    tenant_id=ws.tenant_id,
                    session_id=ws.session_id,
                    artifact_id=other_id,
                    artifact_type=DOMAIN,
                    title=base_card["title"],
                    summary=base_card["summary"],
                    payload=base_card["payload"],
                    refs=[],
                    card=base_card,
                )
            assert (
                ArtifactRow.objects.using("session")
                .filter(session_id=ws.session_id)
                .count()
                == 1
            )
        finally:
            live.stop()

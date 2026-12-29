from __future__ import annotations

import asyncio
import copy
import json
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
from adapter.db.session.models import AuditLog as AuditLogRow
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
from sextans.contracts import SSEEvent, SSEEventType, SubmitExperimentPlanningReportOutput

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

    def admin_dsn(self) -> str:
        cfg = settings.DATABASES["default"]
        return (
            f"host={cfg['HOST']} port={cfg['PORT']} dbname={cfg['NAME']} "
            f"user={cfg['USER']} password={cfg['PASSWORD']}"
        )

    def seed_tool_call(
        self,
        tool_call_id: str,
        run_id: str = "run-1",
        *,
        tool_name: str = "solve_model",
        mcp_server: str = "numerics",
    ) -> None:
        output = {
            "run_id": run_id,
            "run_status": "succeeded",
            "params": {"temp_k": 300.5},
            "metrics": {"yield_rate": 1.25},
        }
        with psycopg.connect(self.admin_dsn()) as conn:
            conn.execute(
                "INSERT INTO session.tool_call (id, tenant_id, session_id, tool_call_id, "
                "mcp_server, tool_name, input, output, status, review_result, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, now())",
                (
                    str(uuid4()),
                    str(self.tenant_id),
                    str(self.session_id),
                    tool_call_id,
                    mcp_server,
                    tool_name,
                    json.dumps({"params": {"temp_k": 300.5}}),
                    json.dumps(output),
                    "success",
                    "allow",
                ),
            )

    @staticmethod
    def report_payload(tool_call_id: str = "tc-solve-1", run_id: str = "run-1") -> dict[str, Any]:
        return {
            "goal": "在催化温度 300.5 K 下提高目标产物收率并保持稳定区间",
            "model_rationale": (
                "基于当前会话正式数值求解结果拟合的热力学稳定模型，目标与约束来自用户给定。"
            ),
            "parameters": {"temp_k": 300.5},
            "quoted_metrics": [
                {
                    "name": "目标产物收率",
                    "metric_key": "yield_rate",
                    "value": 1.25,
                    "unit": "1",
                    "run_id": run_id,
                    "tool_call_id": tool_call_id,
                }
            ],
            "run_refs": [
                {
                    "tool_call_id": tool_call_id,
                    "run_id": run_id,
                    "purpose": "提供目标产物收率的正式求解实测值",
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
    def ensure(self) -> None:
        if self._prepared:
            return
        cfg = settings.DATABASES["default"]
        assert cfg["HOST"] in ("127.0.0.1", "localhost")
        assert int(cfg["PORT"]) != 5432, "tests must never use the shared 5432 PostgreSQL"
        admin_dsn = (
            f"host={cfg['HOST']} port={cfg['PORT']} dbname={cfg['NAME']} "
            f"user={cfg['USER']} password={cfg['PASSWORD']}"
        )
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(
                SQL("ALTER ROLE mcp_planning WITH LOGIN PASSWORD {}").format(
                    Literal(ROLE_PASSWORD)
                )
            )
            conn.execute("CREATE SCHEMA IF NOT EXISTS mcp_planning")
            conn.execute("ALTER SCHEMA mcp_planning OWNER TO mcp_planning")
            conn.execute(
                SQL("GRANT CREATE ON DATABASE {} TO mcp_planning").format(
                    Identifier(str(cfg["NAME"]))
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
            f"{cfg['HOST']}:{cfg['PORT']}/{cfg['NAME']}"
        )


provisioner = PlanningSchemaProvisioner()


class TestPlanningArtifactAuthoritativeReadback:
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
    ) -> SubmitExperimentPlanningReportOutput:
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
        return SubmitExperimentPlanningReportOutput.model_validate(result.structured_content)

    def make_event(
        self, ws: PlanningWorkspace, card: dict[str, Any], **overrides: Any
    ) -> SSEEvent:
        data: dict[str, Any] = {
            "schema_version": card.get("schema_version", "1"),
            "tenant_id": str(ws.tenant_id),
            "artifact_id": card["artifact_id"],
            "artifact_type": DOMAIN,
            "title": card["title"],
            "summary": card["summary"],
            "payload": copy.deepcopy(card["payload"]),
            "refs": list(card.get("refs", [])),
            "supersedes_artifact_id": card.get("supersedes_artifact_id"),
            "revision": card.get("revision", 1),
            "tool_call_id": "tc-solve-1",
            "validation_state": card["validation_state"],
            "validation": copy.deepcopy(card["validation"]),
        }
        data.update(overrides)
        return SSEEvent(
            id=f"evt-{uuid4().hex}",
            type=SSEEventType.ARTIFACT_CREATED,
            session_id=str(ws.session_id),
            data=data,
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
    def test_real_submit_card_via_consumer_readback_persists_pending_review(self) -> None:
        live = self.start_live_planning()
        try:
            ws = self.make_workspace(live.base_url)
            ws.seed_tool_call("tc-solve-1")
            out = self.submit_report(ws, ws.report_payload(), operation_id="op-cp-pass-1")
            assert out.published is True and out.artifact_card is not None
            card_dict = out.artifact_card.model_dump(mode="json")
            event = self.make_event(ws, card_dict)

            consumer, registry, dl = self.make_consumer("pass")
            stream = f"session:{ws.session_id}:events"
            try:
                with self.settings_overrides(ws):
                    consumer.redis_client.xadd(stream, {"event": event.model_dump_json()})
                    consumer.redis_client.zadd(registry, {stream: time.time() + 3600})
                    assert consumer.poll_once(block_ms=0) == 1

                    row = ArtifactRow.objects.using("session").get(
                        id=UUID(card_dict["artifact_id"])
                    )
                    assert row.artifact_type == DOMAIN
                    assert row.status == "pending_review"
                    assert row.validation_state == "verified"
                    assert row.session_id == ws.session_id
                    assert row.tenant_id == ws.tenant_id
                    assert row.revision == 1
                    assert row.payload == card_dict["payload"]
                    assert (
                        row.validation_report["validation_id"]
                        == card_dict["validation"]["validation_id"]
                    )
                    assert row.validation_report["passed"] is True

                    consumer.redis_client.xadd(stream, {"event": event.model_dump_json()})
                    assert consumer.poll_once(block_ms=0) == 1
                    assert ArtifactRow.objects.using("session").filter(id=row.id).count() == 1
            finally:
                self.cleanup_consumer(consumer, registry, dl, [stream])
        finally:
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_mcp_authorizer_http_fetch_hits_planning_and_isolates_tenants(self) -> None:
        live = self.start_live_planning()
        try:
            ws_a = self.make_workspace(live.base_url)
            ws_a.seed_tool_call("tc-solve-1")
            out_a = self.submit_report(ws_a, ws_a.report_payload(), operation_id="op-cp-a")
            assert out_a.artifact_card is not None
            assert out_a.artifact_card.validation is not None
            validation_id = UUID(out_a.artifact_card.validation.validation_id)
            authorizer = McpValidationAuthorizer()
            with self.settings_overrides(ws_a):
                fetched = authorizer.fetch(ws_a.tenant_id, validation_id, DOMAIN)
                assert fetched is not None
                assert fetched == out_a.artifact_card
                assert authorizer.fetch(uuid4(), validation_id, DOMAIN) is None
        finally:
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_tampered_card_fields_leave_no_session_artifact_rows(self) -> None:
        live = self.start_live_planning()
        try:
            ws_base = self.make_workspace(live.base_url)
            ws_base.seed_tool_call("tc-solve-1")
            out = self.submit_report(ws_base, ws_base.report_payload(), "op-tamper-base")
            assert out.artifact_card is not None
            base_card = out.artifact_card.model_dump(mode="json")

            bad_payload = copy.deepcopy(base_card["payload"])
            bad_payload["goal"] = "篡改后的伪造目标"
            tampered_validation = copy.deepcopy(base_card["validation"])
            tampered_validation["input_hash"] = "sha256:" + "0" * 64

            variants = [
                {"payload": bad_payload},
                {"validation": tampered_validation},
                {"refs": ["forged-reference"]},
                {"revision": 2},
                {"artifact_id": str(uuid4())},
                {"title": "伪造标题"},
            ]
            for index, overrides in enumerate(variants):
                ws = self.make_workspace(live.base_url)
                event = self.make_event(ws, base_card, **overrides)
                consumer, registry, dl = self.make_consumer(f"tamper-{index}")
                try:
                    with self.settings_overrides(ws), pytest.raises(InvalidArtifactInput):
                        consumer.handle_event(event)
                finally:
                    self.cleanup_consumer(consumer, registry, dl, [])
                assert (
                    ArtifactRow.objects.using("session")
                    .filter(session_id=ws.session_id)
                    .count()
                    == 0
                )
                assert not AuditLogRow.objects.using("session").filter(
                    tenant_id=ws.tenant_id, action="artifact.created"
                ).exists()

            ws_direct = self.make_workspace(live.base_url)
            other_id = uuid4()
            with self.settings_overrides(ws_direct), pytest.raises(InvalidArtifactInput):
                RecordArtifact(
                    DjangoArtifactRepository(),
                    DjangoSessionRepository(),
                    validation=AuthoritativeArtifactValidation(McpValidationAuthorizer()),
                ).execute(
                    tenant_id=ws_direct.tenant_id,
                    session_id=ws_direct.session_id,
                    artifact_id=other_id,
                    artifact_type=DOMAIN,
                    title=base_card["title"],
                    summary=base_card["summary"],
                    payload=base_card["payload"],
                    refs=list(base_card["refs"]),
                    card={**base_card, "artifact_id": str(other_id)},
                )
            assert (
                ArtifactRow.objects.using("session")
                .filter(session_id=ws_direct.session_id)
                .count()
                == 0
            )
        finally:
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_failed_indeterminate_and_missing_validation_leave_no_artifact(self) -> None:
        live = self.start_live_planning()
        try:
            ws_bash = self.make_workspace(live.base_url)
            ws_bash.seed_tool_call("tc-solve-1", tool_name="Bash", mcp_server="sandbox-bash")
            failed_out = self.submit_report(ws_bash, ws_bash.report_payload(), "op-failed-1")
            assert failed_out.published is False and failed_out.artifact_card is None
            assert failed_out.validation.status.value == "failed"

            ws_ind = self.make_workspace(live.base_url)
            ind_report = ws_ind.report_payload("tc-missing-xyz", "run-missing")
            ind_out = self.submit_report(ws_ind, ind_report, "op-ind-1")
            assert ind_out.published is False and ind_out.artifact_card is None
            assert ind_out.validation.status.value == "indeterminate"

            forged_cases = []
            for source_ws, v_out, status_label in (
                (ws_bash, failed_out, "failed"),
                (ws_ind, ind_out, "indeterminate"),
            ):
                forged_card = {
                    "schema_version": "1",
                    "artifact_type": DOMAIN,
                    "artifact_id": str(uuid4()),
                    "title": v_out.artifact_card.title if v_out.artifact_card else "伪造规划报告",
                    "summary": "伪造的规划产物",
                    "payload": source_ws.report_payload(),
                    "refs": [],
                    "supersedes_artifact_id": None,
                    "revision": 1,
                    "validation": v_out.validation.model_dump(mode="json"),
                    "validation_state": v_out.validation.artifact_state.value,
                }
                forged_cases.append((source_ws, forged_card, status_label))

            for ws, forged_card, label in forged_cases:
                event = self.make_event(ws, forged_card)
                consumer, registry, dl = self.make_consumer(label)
                try:
                    with self.settings_overrides(ws), pytest.raises(InvalidArtifactInput):
                        consumer.handle_event(event)
                finally:
                    self.cleanup_consumer(consumer, registry, dl, [])
                assert (
                    ArtifactRow.objects.using("session")
                    .filter(session_id=ws.session_id)
                    .count()
                    == 0
                )

            # Unvalidated planning report event (no validation -> card=None in consumer).
            ws_missing = self.make_workspace(live.base_url)
            no_val_event = self.make_event(
                ws_missing,
                {
                    "title": "实验规划报告",
                    "summary": "未核验摘要",
                    "payload": ws_missing.report_payload(),
                    "refs": [],
                    "revision": 1,
                    "artifact_id": str(uuid4()),
                    "validation_state": "unverified",
                    "validation": None,
                },
            )
            consumer, registry, dl = self.make_consumer("missing-val")
            try:
                with self.settings_overrides(ws_missing), pytest.raises(InvalidArtifactInput):
                    consumer.handle_event(no_val_event)
            finally:
                self.cleanup_consumer(consumer, registry, dl, [])
            assert (
                ArtifactRow.objects.using("session")
                .filter(session_id=ws_missing.session_id)
                .count()
                == 0
            )

            # Tampered payload delivered via Redis stream is dead-lettered without leaving a row.
            ws_poll = self.make_workspace(live.base_url)
            ws_poll.seed_tool_call("tc-solve-1")
            good_out = self.submit_report(ws_poll, ws_poll.report_payload(), "op-poll-tamper")
            assert good_out.artifact_card is not None
            good_card = good_out.artifact_card.model_dump(mode="json")
            tampered_card = copy.deepcopy(good_card)
            tampered_card["payload"]["parameters"]["temp_k"] = 999.0
            poll_event = self.make_event(ws_poll, tampered_card)
            consumer, registry, dl = self.make_consumer("poll-tamper")
            stream = f"session:{ws_poll.session_id}:events"
            try:
                with self.settings_overrides(ws_poll):
                    consumer.redis_client.xadd(stream, {"event": poll_event.model_dump_json()})
                    consumer.redis_client.zadd(registry, {stream: time.time() + 3600})
                    assert consumer.poll_once(block_ms=0) == 1
                    assert consumer.redis_client.xlen(dl) == 1
                assert (
                    ArtifactRow.objects.using("session")
                    .filter(session_id=ws_poll.session_id)
                    .count()
                    == 0
                )
            finally:
                self.cleanup_consumer(consumer, registry, dl, [stream])
        finally:
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_cross_tenant_validation_id_rejected_without_artifact(self) -> None:
        live = self.start_live_planning()
        try:
            ws_a = self.make_workspace(live.base_url)
            ws_a.seed_tool_call("tc-solve-1")
            out_a = self.submit_report(ws_a, ws_a.report_payload(), "op-tenant-a")
            assert out_a.artifact_card is not None
            card_a = out_a.artifact_card.model_dump(mode="json")

            ws_b = self.make_workspace(live.base_url)
            ws_b.seed_tool_call("tc-solve-1")
            out_b = self.submit_report(ws_b, ws_b.report_payload(), "op-tenant-b")
            assert out_b.artifact_card is not None
            card_b = out_b.artifact_card.model_dump(mode="json")

            consumer, registry, dl = self.make_consumer("cross-tenant")
            try:
                # 1) Foreign card B delivered under tenant A's session.
                foreign_event = self.make_event(ws_a, card_b, artifact_id=card_b["artifact_id"])
                with self.settings_overrides(ws_a), pytest.raises(InvalidArtifactInput):
                    consumer.handle_event(foreign_event)

                # 2) Tenant A's card fields with tenant B's validation_id.
                swapped_validation = copy.deepcopy(card_a)
                swapped_validation["validation"] = card_b["validation"]
                swapped_validation["validation_state"] = card_b["validation_state"]
                swap_event = self.make_event(
                    ws_a, swapped_validation, artifact_id=str(uuid4())
                )
                with self.settings_overrides(ws_a), pytest.raises(InvalidArtifactInput):
                    consumer.handle_event(swap_event)

                assert (
                    ArtifactRow.objects.using("session")
                    .filter(session_id=ws_a.session_id)
                    .count()
                    == 0
                )

                # Positive control: tenant B's own card lands for tenant B.
                own_event_b = self.make_event(ws_b, card_b)
                with self.settings_overrides(ws_b):
                    consumer.handle_event(own_event_b)
                assert (
                    ArtifactRow.objects.using("session")
                    .filter(session_id=ws_b.session_id, status="pending_review")
                    .count()
                    == 1
                )
            finally:
                self.cleanup_consumer(consumer, registry, dl, [])
        finally:
            live.stop()

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import psycopg
import pytest
import redis
import uvicorn
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from adapter.web.serializers import ApiPayloadSerializer
from django.conf import settings
from django.test import override_settings
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from planning.config import Settings as PlanningSettings
from planning.main import PlanningApplication
from redis.exceptions import RedisError
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.common import InternalToken
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEvent,
    SSEEventType,
    ToolResultEnvelope,
)

from services.planning_test_database import PlanningTestDatabase

SHARED_SECRET = "issue200-e2e-shared-jwt-secret-0123456789abcdef"
ROLE_PASSWORD = "issue200_e2e_role_pw_0123456789"


class PrivateRedisServer:
    """Disposable redis-server in system tmp for hosts that configure shared 6379."""

    SHARED_PORT = 6379

    def __init__(self) -> None:
        self.tmp_dir: str | None = None
        self.port = 0
        self.process: subprocess.Popen[bytes] | None = None

    def binary(self) -> str | None:
        found = shutil.which("redis-server")
        if found:
            return found
        for candidate in (
            "/opt/homebrew/bin/redis-server",
            "/usr/local/bin/redis-server",
            "/usr/bin/redis-server",
        ):
            if Path(candidate).is_file():
                return candidate
        return None

    def free_port(self) -> int:
        while True:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            if port != self.SHARED_PORT:
                return port

    def ensure_started(self) -> PrivateRedisServer:
        if self.process is not None:
            return self
        binary = self.binary()
        if binary is None:
            pytest.skip("redis-server binary unavailable for shared-port E2E isolation")
        self.tmp_dir = tempfile.mkdtemp(prefix="sextans-e2e-redis-", dir=tempfile.gettempdir())
        self.port = self.free_port()
        self.process = subprocess.Popen(
            [
                binary,
                "--bind",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--save",
                "",
                "--appendonly",
                "no",
                "--dir",
                self.tmp_dir,
                "--protected-mode",
                "yes",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        atexit.register(self.stop)
        self.wait_ready()
        return self

    def wait_ready(self) -> None:
        client = redis.Redis(host="127.0.0.1", port=self.port)
        try:
            for _ in range(200):
                try:
                    if client.ping():
                        return
                except RedisError:
                    time.sleep(0.05)
            raise RuntimeError(f"private redis-server on port {self.port} did not start")
        finally:
            client.close()

    def url(self) -> str:
        return f"redis://127.0.0.1:{self.port}/0"

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
            self.process = None
        if self.tmp_dir:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self.tmp_dir = None


class PrivateRedisEnvironment:
    """Process-wide lazy owner of the private Redis used when 6379 is configured."""

    def __init__(self) -> None:
        self._server: PrivateRedisServer | None = None

    def server(self) -> PrivateRedisServer:
        if self._server is None:
            self._server = PrivateRedisServer().ensure_started()
        return self._server


private_redis = PrivateRedisEnvironment()


class LivePlanningHttpServer:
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
        raise RuntimeError("live planning server failed to start")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=15)

    def _serve(self, sock: socket.socket) -> None:
        assert self._server is not None
        asyncio.run(self._server.serve(sockets=[sock]))


class PlanningPublicationEnvironment:
    """Private PG/Redis environment, live planning server and runtime graph factory."""

    def __init__(self) -> None:
        self._planning = PlanningTestDatabase(
            name=f"planning_publication_itest_{uuid4().hex[:8]}",
            password=ROLE_PASSWORD,
            jwt_secret=SHARED_SECRET,
        )

    def admin_dsn(self) -> str:
        cfg = settings.DATABASES["default"]
        assert cfg["HOST"] in ("127.0.0.1", "localhost")
        return (
            f"host={cfg['HOST']} port={cfg['PORT']} dbname={cfg['NAME']} "
            f"user={cfg['USER']} password={cfg['PASSWORD']}"
        )

    def redis_url(self) -> str:
        configured = urlparse(settings.REDIS_URL)
        if configured.port == PrivateRedisServer.SHARED_PORT:
            return private_redis.server().url()
        return settings.REDIS_URL

    def redis_client(self) -> redis.Redis:
        url = self.redis_url()
        parsed = urlparse(url)
        assert parsed.hostname in ("127.0.0.1", "localhost")
        assert parsed.port != PrivateRedisServer.SHARED_PORT, (
            "E2E must never use shared Redis 6379"
        )
        client = redis.Redis.from_url(url, decode_responses=True)
        assert client.ping() is True
        return client

    def planning_admin_dsn(self) -> str:
        return self._planning.admin_dsn()

    def ensure_planning_schema(self) -> str:
        self._planning.ensure()
        return self.owner_url()

    def owner_url(self) -> str:
        return self._planning.owner_url()

    def drop_planning_database(self) -> None:
        self._planning.drop()

    def start_live_planning(self) -> LivePlanningHttpServer:
        self.ensure_planning_schema()
        live = LivePlanningHttpServer(
            PlanningApplication(
                PlanningSettings(
                    database_url=self.owner_url(),
                    internal_jwt_secret=SHARED_SECRET,
                    required_scope="mcp:planning",
                )
            ).app
        )
        live.start()
        return live

    def make_workspace(self, base_url: str) -> Workspace:
        tenant_id, session_id, user_id = uuid4(), uuid4(), uuid4()
        with psycopg.connect(self.admin_dsn()) as conn:
            conn.execute(
                "INSERT INTO session.session (id, tenant_id, user_id, kind, status, "
                "review_mode, run_state, depth, waiting_for, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'research_task', 'active', 'auto', 'idle', 0, "
                "'[]'::jsonb, now(), now())",
                (str(session_id), str(tenant_id), str(user_id)),
            )
        return Workspace(
            tenant_id=tenant_id,
            session_id=session_id,
            user_id=user_id,
            mcp_url=f"{base_url}/mcp",
        )

    def report_payload(self, goal: str | None = None) -> dict[str, Any]:
        return {
            "goal": goal or "在催化温度 300.5 K 下提高目标产物收率并保持稳定区间",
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
            "exploratory_notes": "",
        }

    def make_graph(
        self,
        workspace: Workspace,
        tool_calls: list[dict[str, Any]],
        planning_tools: dict[str, Any],
        extra_tools: dict[str, Any] | None = None,
        sequential: bool = False,
    ) -> tuple[Any, RuntimeEventCollector, RunOrchestrator]:
        turns = (
            [AIMessage(content="", tool_calls=[call]) for call in tool_calls]
            if sequential
            else [AIMessage(content="", tool_calls=tool_calls)]
        )
        turns.append(AIMessage(content="已按要求处理实验规划报告流程"))
        model = ScriptedToolModel(turns=turns)
        tools = dict(planning_tools)
        tools.update(extra_tools or {})
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        events = RuntimeEventCollector()
        graph = ReActGraph(
            model,
            tools=tools,
            checkpointer=InMemorySaver(),
            policy=policy,
            skills=skills,
            catalog=catalog,
            events=events,
            archive=InMemoryArchiveRecorder(),
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills
        )
        return graph, events, orchestrator

    def run_request(self, workspace: Workspace) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=workspace.session_id,
            tenant_id=workspace.tenant_id,
            user_id=workspace.user_id,
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "请完成数值建模并提交规划报告"}],
            ),
            request_id=f"req-{uuid4().hex[:10]}",
            review_mode=ReviewMode.AUTO,
            active_skills=["numerical_modeling"],
            role="researcher",
        )

    def resume_request(
        self,
        workspace: Workspace,
        interrupt_id: str,
        action: InterruptAction,
        args: dict[str, Any] | None = None,
    ) -> RuntimeResumeRequest:
        return RuntimeResumeRequest(
            session_id=workspace.session_id,
            tenant_id=workspace.tenant_id,
            user_id=workspace.user_id,
            interrupt_id=interrupt_id,
            idempotency_key=f"idem-{uuid4().hex}",
            response=InterruptResponse(action=action, args=args),
            request_id=f"req-res-{uuid4().hex[:10]}",
        )

    def planning_registry_tools(self, workspace: Workspace) -> dict[str, Any]:
        client = McpToolClient(
            McpServerConfig(
                name="planning",
                url=workspace.mcp_url,
                scope="mcp:planning",
            ),
            SHARED_SECRET,
        )
        tools = asyncio.run(McpToolRegistry([client], ToolCatalog.default()).discover())
        assert "get_validation_report" not in tools
        assert "validate_experiment_planning_report" not in tools
        for name in (
            "submit_experiment_planning_report",
            "search_experiment_planning_reports",
        ):
            assert name in tools
        return tools

    def seed_bash_evidence(
        self,
        workspace: Workspace,
        tools: dict[str, Any],
        harness: ConsumerHarness,
        tool_call_id: str,
    ) -> None:
        def bash_stub(args: dict[str, Any]) -> dict[str, Any]:
            return ToolResultEnvelope.wrap(
                {
                    "ok": True,
                    "mcp_server": "sandbox-bash",
                    "exploratory": True,
                    "kind": "draft_smoke",
                    "exit_code": 0,
                    "stdout": "draft yield_rate=1.25\n",
                }
            ).model_dump(mode="json")

        _g, events, orch = self.make_graph(
            workspace,
            [{"name": "Bash", "args": {"command": "python draft.py"}, "id": tool_call_id}],
            tools,
            extra_tools={"Bash": bash_stub},
        )
        asyncio.run(orch.run(self.run_request(workspace), f"run-bash-{uuid4().hex[:8]}"))
        harness.push_and_consume(events.sse_events())

        row = ToolCallRow.objects.using("session").get(
            session_id=workspace.session_id, tool_call_id=tool_call_id
        )
        assert row.tool_name == "Bash"
        assert row.mcp_server == "sandbox-bash"
        assert row.status == "success"

    def submission_counts(self, workspace: Workspace) -> tuple[int, int]:
        with psycopg.connect(self.planning_admin_dsn()) as conn:
            submissions = conn.execute(
                "SELECT count(*) FROM report_submission WHERE session_id = %s",
                (str(workspace.session_id),),
            ).fetchone()[0]
            publications = conn.execute(
                "SELECT count(*) FROM report_publication WHERE session_id = %s",
                (str(workspace.session_id),),
            ).fetchone()[0]
        return int(submissions), int(publications)

    def publication(self, workspace: Workspace) -> tuple[Any, dict[str, Any], dict[str, Any]]:
        with psycopg.connect(self.planning_admin_dsn()) as conn:
            row = conn.execute(
                "SELECT artifact_id, card, payload FROM report_publication "
                "WHERE session_id = %s",
                (str(workspace.session_id),),
            ).fetchone()
        assert row is not None
        return row[0], dict(row[1]), dict(row[2])

    @staticmethod
    def artifact_row_count(workspace: Workspace) -> int:
        return ArtifactRow.objects.using("session").filter(session_id=workspace.session_id).count()

    def settings_overrides(self, workspace: Workspace) -> Any:
        return override_settings(
            INTERNAL_JWT_SECRET=SHARED_SECRET,
            MCP_PLANNING_URL=workspace.mcp_url,
            MCP_PLANNING_SCOPE="mcp:planning",
        )


@dataclass(frozen=True)
class Workspace:
    tenant_id: UUID
    session_id: UUID
    user_id: UUID
    mcp_url: str

    def token(self) -> str:
        return InternalToken.issue(
            secret=SHARED_SECRET,
            tenant_id=str(self.tenant_id),
            user_id=str(self.user_id),
            request_id=uuid4().hex,
            scope="mcp:planning",
            role="researcher",
            session_id=str(self.session_id),
        )


class RuntimeEventCollector:
    def __init__(self) -> None:
        self.items: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id: Any, event_type: SSEEventType, data: dict[str, Any]) -> str:
        self.items.append((str(session_id), event_type, data))
        return str(len(self.items))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.items if kind == event_type]

    def sse_events(self) -> list[SSEEvent]:
        now = datetime.now(UTC)
        return [
            SSEEvent(
                id=f"evt-{uuid4().hex}",
                type=event_type,
                session_id=sid,
                data=data,
                created_at=now,
            )
            for sid, event_type, data in self.items
        ]


class ConsumerHarness:
    """Real Redis Stream delivery on private Redis + real EventConsumer.poll_once."""

    def __init__(self, label: str) -> None:
        self.infra = PlanningPublicationEnvironment()
        self.client = self.infra.redis_client()
        token = uuid4().hex[:10]
        self.registry = f"test:issue200:registry:{label}:{token}"
        self.stream = f"test:issue200:stream:{label}:{token}"
        self.dl = f"{self.registry}:dead"
        self.group = f"group-{token}"
        self.consumer = EventConsumer(
            client=self.client,
            group=self.group,
            claim_idle_ms=0,
            registry_key=self.registry,
            dead_letter_stream=self.dl,
        )
        self.pushed_ids: set[str] = set()

    def push_and_consume(self, events: list[SSEEvent]) -> None:
        selected = [e for e in events if e.id not in self.pushed_ids]
        for event in selected:
            self.client.xadd(self.stream, {"event": event.model_dump_json()})
        for e in selected:
            self.pushed_ids.add(e.id)
        self.client.zadd(self.registry, {self.stream: time.time() + 3600})
        self.consumer.poll_once(block_ms=100)
        for _ in range(20):
            processed = self.consumer.poll_once(block_ms=50)
            pending = self.client.xpending(self.stream, self.group)
            if processed == 0 and int(pending.get("pending", 0)) == 0:
                break

    def close(self) -> None:
        self.client.delete(self.stream, self.dl, self.registry)
        self.client.close()
        self.consumer.redis_client.close()


class TestPlanningPublicationEndToEnd:
    @pytest.fixture(autouse=True)
    def environment(self) -> Any:
        env = PlanningPublicationEnvironment()
        self.env = env
        env.admin_dsn()
        client = env.redis_client()
        client.close()
        try:
            yield
        finally:
            env.drop_planning_database()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_submit_reject_after_human_gate_keeps_zero_submissions_and_artifacts(self) -> None:
        live = self.env.start_live_planning()
        harness = ConsumerHarness("reject")
        try:
            workspace = self.env.make_workspace(live.base_url)
            tools = self.env.planning_registry_tools(workspace)
            report = self.env.report_payload()
            _g, events, orch = self.env.make_graph(
                workspace,
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": {"report": report},
                        "id": "tc-submit-rej",
                    }
                ],
                tools,
            )
            asyncio.run(orch.run(self.env.run_request(workspace), "run-rej"))
            interrupts = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
            assert len(interrupts) == 1
            assert interrupts[0]["reviews"][0]["tool_name"] == "submit_experiment_planning_report"
            # Submit never reached planning before confirm.
            assert self.env.submission_counts(workspace) == (0, 0)
            assert self.env.artifact_row_count(workspace) == 0

            asyncio.run(
                orch.resume(
                    self.env.resume_request(
                        workspace,
                        interrupts[0]["interrupt_id"],
                        InterruptAction.REJECT,
                    ),
                    "run-rej-resume",
                )
            )
            assert self.env.submission_counts(workspace) == (0, 0)
            assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
            assert self.env.artifact_row_count(workspace) == 0
            assert self.env.submission_counts(workspace) == (0, 0)
        finally:
            harness.close()
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    @pytest.mark.parametrize("case", ["bash_evidence", "tampered_metric"])
    def test_confirmed_submit_without_solve_evidence_publishes_plain_artifact(
        self, case: str
    ) -> None:
        live = self.env.start_live_planning()
        harness = ConsumerHarness(f"plain-{case}")
        try:
            workspace = self.env.make_workspace(live.base_url)
            tools = self.env.planning_registry_tools(workspace)
            if case == "bash_evidence":
                self.env.seed_bash_evidence(workspace, tools, harness, "tc-bash-f")
            report = self.env.report_payload()
            if case == "tampered_metric":
                report["quoted_metrics"][0]["value"] = 9.99

            _g, events, orch = self.env.make_graph(
                workspace,
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": {"report": report},
                        "id": f"tc-submit-{case}",
                    }
                ],
                tools,
            )
            asyncio.run(orch.run(self.env.run_request(workspace), f"run-f-{case}"))
            interrupts = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
            assert len(interrupts) == 1
            assert self.env.submission_counts(workspace) == (0, 0)
            assert self.env.artifact_row_count(workspace) == 0
            assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []

            asyncio.run(
                orch.resume(
                    self.env.resume_request(
                        workspace,
                        interrupts[0]["interrupt_id"],
                        InterruptAction.CONFIRM,
                    ),
                    f"run-f-{case}-resume",
                )
            )

            assert self.env.submission_counts(workspace) == (1, 1)
            created = events.of_type(SSEEventType.ARTIFACT_CREATED)
            assert len(created) == 1
            assert created[0]["validation"] is None
            assert created[0]["validation_state"] == "unverified"
            assert created[0]["payload"]["quoted_metrics"][0]["value"] == (
                9.99 if case == "tampered_metric" else 1.25
            )

            completed = [
                item
                for item in events.of_type(SSEEventType.TOOL_CALL_COMPLETED)
                if item["tool_name"] == "submit_experiment_planning_report"
            ]
            assert len(completed) == 1
            out = completed[0]["output"]
            assert completed[0]["status"] == "success"
            assert out["published"] is True
            assert out["artifact_card"]["validation"] is None
            assert out["artifact_card"]["validation_state"] == "unverified"

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
            assert self.env.artifact_row_count(workspace) == 1
            row = ArtifactRow.objects.using("session").get(
                id=UUID(created[0]["artifact_id"])
            )
            assert row.artifact_type == "experiment_planning_report"
            assert row.status == "pending_review"
            assert row.validation_state == "unverified"
            assert row.validation_report is None
        finally:
            harness.close()
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_confirmed_valid_submit_readback_session_artifact_and_frontend(self) -> None:
        live = self.env.start_live_planning()
        harness = ConsumerHarness("pass")
        try:
            workspace = self.env.make_workspace(live.base_url)
            tools = self.env.planning_registry_tools(workspace)
            report = self.env.report_payload()
            _g, events, orch = self.env.make_graph(
                workspace,
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": {"report": report},
                        "id": "tc-submit-pass",
                    }
                ],
                tools,
            )
            asyncio.run(orch.run(self.env.run_request(workspace), "run-pass"))
            interrupts = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
            assert len(interrupts) == 1
            assert self.env.submission_counts(workspace) == (0, 0)
            assert self.env.artifact_row_count(workspace) == 0

            asyncio.run(
                orch.resume(
                    self.env.resume_request(
                        workspace,
                        interrupts[0]["interrupt_id"],
                        InterruptAction.CONFIRM,
                    ),
                    "run-pass-resume",
                )
            )
            assert self.env.submission_counts(workspace) == (1, 1)

            artifact_id, card, payload = self.env.publication(workspace)
            assert str(card["artifact_id"]) == str(artifact_id)
            assert card["validation"] is None
            assert card["validation_state"] == "unverified"
            assert payload == report

            completed = [
                item
                for item in events.of_type(SSEEventType.TOOL_CALL_COMPLETED)
                if item["tool_name"] == "submit_experiment_planning_report"
            ][0]["output"]
            assert completed["published"] is True
            assert completed["artifact_card"]["artifact_id"] == str(artifact_id)
            assert completed["artifact_card"]["payload"] == payload
            assert completed["artifact_card"]["validation"] is None

            created = events.of_type(SSEEventType.ARTIFACT_CREATED)
            assert len(created) == 1
            event_data = created[0]
            assert event_data["artifact_id"] == str(artifact_id)
            assert event_data["artifact_type"] == "experiment_planning_report"
            assert event_data["title"] == card["title"]
            assert event_data["summary"] == card["summary"]
            assert event_data["payload"] == payload
            assert event_data["refs"] == [str(artifact_id)]
            assert event_data["revision"] == card["revision"]
            assert event_data["supersedes_artifact_id"] is None
            assert event_data["validation"] is None
            assert event_data["validation_state"] == "unverified"

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
                domain_artifact = DjangoArtifactRepository().get(
                    workspace.tenant_id, workspace.session_id, UUID(str(artifact_id))
                )
                assert domain_artifact is not None

            row = ArtifactRow.objects.using("session").get(id=UUID(str(artifact_id)))
            assert row.artifact_type == "experiment_planning_report"
            assert row.status == "pending_review"
            assert row.validation_state == "unverified"
            assert row.payload == payload
            assert row.refs == [str(artifact_id)]
            assert row.revision == card["revision"]
            assert row.title == card["title"]
            assert row.summary == card["summary"]
            assert row.validation_report is None

            serialized = ApiPayloadSerializer().artifact(domain_artifact)
            assert serialized["id"] == str(artifact_id)
            assert serialized["payload"] == payload
            assert serialized["refs"] == [str(artifact_id)]
            assert serialized["revision"] == card["revision"]
            assert serialized.get("validation_report") is None
            assert serialized["title"] == card["title"]
            assert serialized["summary"] == card["summary"]

            out_path = os.environ.get("ISSUE200_E2E_ARTIFACT_OUT")
            if out_path:
                Path(out_path).write_text(
                    json.dumps(
                        {"artifact": serialized, "publication_card": completed["artifact_card"]},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
        finally:
            harness.close()
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_edit_gate_reevaluates_and_submits_edited_report_over_real_http(self) -> None:
        live = self.env.start_live_planning()
        harness = ConsumerHarness("edit")
        try:
            workspace = self.env.make_workspace(live.base_url)
            tools = self.env.planning_registry_tools(workspace)
            _g, events, orch = self.env.make_graph(
                workspace,
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": {"report": self.env.report_payload(goal="原始草稿目标")},
                        "id": "tc-submit-edit",
                    }
                ],
                tools,
            )
            asyncio.run(orch.run(self.env.run_request(workspace), "run-edit"))
            interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]
            assert self.env.submission_counts(workspace) == (0, 0)

            edited_report = self.env.report_payload(goal="用户确认时编辑后的实验目标")
            asyncio.run(
                orch.resume(
                    self.env.resume_request(
                        workspace,
                        interrupt_id,
                        InterruptAction.EDIT,
                        args={"report": edited_report},
                    ),
                    "run-edit-resume",
                )
            )
            assert self.env.submission_counts(workspace) == (1, 1)
            created = events.of_type(SSEEventType.ARTIFACT_CREATED)
            assert len(created) == 1
            assert created[0]["payload"]["goal"] == "用户确认时编辑后的实验目标"

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
            assert self.env.artifact_row_count(workspace) == 1
        finally:
            harness.close()
            live.stop()

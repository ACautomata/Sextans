from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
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
from adapter.domain.mcp_validation import McpValidationAuthorizer
from adapter.events.consumer import EventConsumer
from adapter.web.serializers import ApiPayloadSerializer
from django.conf import settings
from django.test import override_settings
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from planning.config import Settings as PlanningSettings
from planning.main import PlanningApplication
from psycopg import sql as pg_sql
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.ports import FormalSolveEvidence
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

SHARED_SECRET = "issue200-e2e-shared-jwt-secret-0123456789abcdef"
ROLE_PASSWORD = "issue200_e2e_role_pw_0123456789"
REPO_ROOT = Path(__file__).resolve().parents[3]
PLANNING_ROOT = REPO_ROOT / "services" / "mcp" / "planning"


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

    def admin_dsn(self) -> str:
        cfg = settings.DATABASES["default"]
        assert cfg["HOST"] in ("127.0.0.1", "localhost")
        assert int(cfg["PORT"]) != 5432, "E2E must never use shared PostgreSQL 5432"
        return (
            f"host={cfg['HOST']} port={cfg['PORT']} dbname={cfg['NAME']} "
            f"user={cfg['USER']} password={cfg['PASSWORD']}"
        )

    def redis_client(self) -> redis.Redis:
        parsed = urlparse(os.environ["REDIS_URL"])
        assert parsed.hostname in ("127.0.0.1", "localhost")
        assert parsed.port != 6379, "E2E must never use shared Redis 6379"
        client = redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
        assert client.ping() is True
        return client

    def ensure_planning_schema(self) -> str:
        admin_dsn = self.admin_dsn()
        cfg = settings.DATABASES["default"]
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning') THEN
                        CREATE ROLE mcp_planning NOINHERIT LOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning_read') THEN
                        CREATE ROLE mcp_planning_read NOLOGIN;
                    END IF;
                END $$;
                """
            )
            conn.execute(
                pg_sql.SQL("ALTER ROLE mcp_planning WITH LOGIN NOINHERIT PASSWORD {}").format(
                    pg_sql.Literal(ROLE_PASSWORD)
                )
            )
            conn.execute("GRANT mcp_planning_read TO mcp_planning")
            conn.execute("CREATE SCHEMA IF NOT EXISTS mcp_planning")
            conn.execute("ALTER SCHEMA mcp_planning OWNER TO mcp_planning")
            conn.execute(
                pg_sql.SQL("GRANT CREATE ON DATABASE {} TO mcp_planning").format(
                    pg_sql.Identifier(str(cfg["NAME"]))
                )
            )
            conn.execute("GRANT USAGE ON SCHEMA session TO mcp_planning_read")
            conn.execute("GRANT SELECT ON session.tool_call TO mcp_planning_read")

        owner_url = self.owner_url()
        env = {
            **os.environ,
            "DATABASE_URL": owner_url,
            "PLANNING_DATABASE_URL": owner_url,
            "INTERNAL_JWT_SECRET": SHARED_SECRET,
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
        return owner_url

    def owner_url(self) -> str:
        cfg = settings.DATABASES["default"]
        return (
            f"postgresql://mcp_planning:{ROLE_PASSWORD}@{cfg['HOST']}:{cfg['PORT']}/{cfg['NAME']}"
        )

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

    def report_payload(
        self, tool_call_id: str, run_id: str, goal: str | None = None
    ) -> dict[str, Any]:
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

    def solve_evidence_source(self, workspace: Workspace) -> Any:
        rows = list(
            ToolCallRow.objects.using("session")
            .filter(
                session_id=workspace.session_id,
                tenant_id=workspace.tenant_id,
                tool_name="solve_model",
            )
            .values("tool_call_id", "mcp_server", "status", "review_result", "input", "output")
        )
        confirmed: list[dict[str, Any]] = []
        for row in rows:
            out = row["output"] if isinstance(row["output"], dict) else {}
            inp = row["input"] if isinstance(row["input"], dict) else {}
            if (
                row["mcp_server"] == "numerics"
                and row["review_result"] not in (None, "", "deny")
                and row["status"] == "success"
                and not out.get("pending")
                and out.get("run_status") == "succeeded"
            ):
                confirmed.append(
                    {
                        "tool_call_id": row["tool_call_id"],
                        "run_id": str(out.get("run_id") or ""),
                        "params": inp.get("params") or out.get("params") or {},
                    }
                )
        return DbProjectedSolveSource(tuple(confirmed))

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
            formal_solve_source=self.solve_evidence_source(workspace),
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
            stage="molecule",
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
        for name in (
            "submit_experiment_planning_report",
            "validate_experiment_planning_report",
            "search_experiment_planning_reports",
        ):
            assert name in tools
        return tools

    def seed_solve_evidence(
        self,
        workspace: Workspace,
        tools: dict[str, Any],
        harness: ConsumerHarness,
        tool_call_id: str,
        run_id: str,
        *,
        yield_rate: float = 1.25,
    ) -> None:
        def solve_stub(args: dict[str, Any]) -> dict[str, Any]:
            return ToolResultEnvelope.wrap(
                {
                    "ok": True,
                    "mcp_server": "numerics",
                    "run_id": run_id,
                    "run_status": "succeeded",
                    "metrics": {"yield_rate": yield_rate},
                    "params": args.get("params", {}),
                }
            ).model_dump(mode="json")

        _g, events, orch = self.make_graph(
            workspace,
            [
                {
                    "name": "solve_model",
                    "args": {
                        "code": "print('formal solve')",
                        "params": {"temp_k": 300.5},
                    },
                    "id": tool_call_id,
                }
            ],
            tools,
            extra_tools={"solve_model": solve_stub},
        )
        asyncio.run(orch.run(self.run_request(workspace), f"run-solve-{uuid4().hex[:8]}"))
        harness.push_and_consume(events.sse_events())

        row = ToolCallRow.objects.using("session").get(
            session_id=workspace.session_id, tool_call_id=tool_call_id
        )
        assert row.tool_name == "solve_model"
        assert row.mcp_server == "numerics"
        assert row.status == "success"
        assert row.review_result == "allow"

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

    def submission_counts(self, workspace: Workspace) -> tuple[int, int, int]:
        with psycopg.connect(self.admin_dsn()) as conn:
            submits = conn.execute(
                "SELECT count(*) FROM mcp_planning.report_submission "
                "WHERE session_id = %s AND submission_kind = 'submit'",
                (str(workspace.session_id),),
            ).fetchone()[0]
            validate_only = conn.execute(
                "SELECT count(*) FROM mcp_planning.report_submission "
                "WHERE session_id = %s AND submission_kind = 'validate_only'",
                (str(workspace.session_id),),
            ).fetchone()[0]
            publications = conn.execute(
                "SELECT count(*) FROM mcp_planning.report_publication WHERE session_id = %s",
                (str(workspace.session_id),),
            ).fetchone()[0]
        return int(submits), int(validate_only), int(publications)

    @staticmethod
    def artifact_row_count(workspace: Workspace) -> int:
        return ArtifactRow.objects.using("session").filter(session_id=workspace.session_id).count()

    def settings_overrides(self, workspace: Workspace) -> Any:
        return override_settings(
            INTERNAL_JWT_SECRET=SHARED_SECRET,
            MCP_PLANNING_URL=workspace.mcp_url,
            MCP_PLANNING_SCOPE="mcp:planning",
        )


class DbProjectedSolveSource:
    """FormalSolveRecordSource double fed by projected session.tool_call rows."""

    def __init__(self, runs: tuple[dict[str, Any], ...]) -> None:
        self._runs = runs

    async def fetch_solve_records(self, tenant_id: str, session_id: str) -> FormalSolveEvidence:
        return FormalSolveEvidence(confirmed_runs=self._runs)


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
        # Drain until group pending and new entries are empty.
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
        yield

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_validate_precheck_then_reject_keeps_zero_submit_calls_and_zero_artifacts(self) -> None:
        live = self.env.start_live_planning()
        harness = ConsumerHarness("reject")
        try:
            workspace = self.env.make_workspace(live.base_url)
            tools = self.env.planning_registry_tools(workspace)
            self.env.seed_solve_evidence(workspace, tools, harness, "tc-solve-rej", "run-rej-1")

            report = self.env.report_payload("tc-solve-rej", "run-rej-1")
            _g, events, orch = self.env.make_graph(
                workspace,
                [
                    {
                        "name": "validate_experiment_planning_report",
                        "args": {"report": report},
                        "id": "tc-validate-rej",
                    },
                    {
                        "name": "submit_experiment_planning_report",
                        "args": {"report": report},
                        "id": "tc-submit-rej",
                    },
                ],
                tools,
                sequential=True,
            )
            asyncio.run(orch.run(self.env.run_request(workspace), "run-rej"))
            assert len(events.of_type(SSEEventType.INTERRUPT_REQUESTED)) == 1
            assert (
                events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["reviews"][0]["tool_name"]
                == "submit_experiment_planning_report"
            )
            # Only validate_only audit exists; submit never reached planning before confirm.
            assert self.env.submission_counts(workspace) == (0, 1, 0)
            assert self.env.artifact_row_count(workspace) == 0

            interrupts = events.of_type(SSEEventType.INTERRUPT_REQUESTED)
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
            assert self.env.submission_counts(workspace) == (0, 1, 0)
            assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
            assert self.env.artifact_row_count(workspace) == 0
            assert (
                ToolCallRow.objects.using("session")
                .filter(
                    session_id=workspace.session_id, tool_name="validate_experiment_planning_report"
                )
                .count()
                == 1
            )
        finally:
            harness.close()
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    @pytest.mark.parametrize("case", ["bash_evidence", "tampered_metric"])
    def test_confirmed_submit_sql_failure_publishes_no_artifact(self, case: str) -> None:
        live = self.env.start_live_planning()
        harness = ConsumerHarness(f"fail-{case}")
        try:
            workspace = self.env.make_workspace(live.base_url)
            tools = self.env.planning_registry_tools(workspace)
            self.env.seed_solve_evidence(workspace, tools, harness, "tc-solve-f", "run-f-1")
            if case == "bash_evidence":
                self.env.seed_bash_evidence(workspace, tools, harness, "tc-bash-f")
                report = self.env.report_payload("tc-bash-f", "run-f-1")
            else:
                report = self.env.report_payload("tc-solve-f", "run-f-1")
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
            if case == "bash_evidence":
                # #201 gate DENYs Bash draft citations before human gate or planning MCP;
                # SQL-level Bash rejection is covered by planning policy/MCP tests.
                assert interrupts == []
                denied = [
                    item
                    for item in events.of_type(SSEEventType.REVIEW_DECIDED)
                    if item["tool_name"] == "submit_experiment_planning_report"
                ]
                assert len(denied) == 1
                assert denied[0]["decision"] == "deny"
                assert denied[0]["rule"] == "numerical_plan_reference"
                assert self.env.submission_counts(workspace) == (0, 0, 0)
                assert self.env.artifact_row_count(workspace) == 0
                assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []
                return
            assert len(interrupts) == 1
            assert self.env.submission_counts(workspace) == (0, 0, 0)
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

            submits, validate_only, publications = self.env.submission_counts(workspace)
            assert (submits, validate_only, publications) == (1, 0, 0)
            assert events.of_type(SSEEventType.ARTIFACT_CREATED) == []

            completed = [
                item
                for item in events.of_type(SSEEventType.TOOL_CALL_COMPLETED)
                if item["tool_name"] == "submit_experiment_planning_report"
            ]
            assert len(completed) == 1
            out = completed[0]["output"]
            assert completed[0]["status"] == "success"
            assert out["published"] is False
            assert out["artifact_card"] is None
            assert out["validation"]["passed"] is False
            assert out["validation"]["status"] == "failed"
            if case == "bash_evidence":
                assert any(
                    "非正式求解记录" in issue["message"]
                    for issue in out["validation"]["violations"]
                )

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
            # Consumer really processed the submit tool_call rows, but no artifact row exists.
            assert (
                ToolCallRow.objects.using("session")
                .filter(
                    session_id=workspace.session_id,
                    tool_name="submit_experiment_planning_report",
                    status="success",
                )
                .count()
                == 1
            )
            assert self.env.artifact_row_count(workspace) == 0
        finally:
            harness.close()
            live.stop()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_confirmed_valid_card_passthrough_readback_session_artifact_and_frontend(
        self,
    ) -> None:
        live = self.env.start_live_planning()
        harness = ConsumerHarness("pass")
        try:
            workspace = self.env.make_workspace(live.base_url)
            tools = self.env.planning_registry_tools(workspace)
            self.env.seed_solve_evidence(workspace, tools, harness, "tc-solve-pass", "run-pass-1")

            report = self.env.report_payload("tc-solve-pass", "run-pass-1")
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
            assert self.env.submission_counts(workspace) == (0, 0, 0)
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
            assert self.env.submission_counts(workspace) == (1, 0, 1)

            # Fetch authoritative card via planning get_validation_report over HTTP.
            with psycopg.connect(self.env.owner_url()) as conn:
                validation_id = conn.execute(
                    "SELECT validation_id FROM mcp_planning.report_publication "
                    "WHERE session_id = %s",
                    (str(workspace.session_id),),
                ).fetchone()[0]

            async def read_card() -> dict[str, Any]:
                service_token = InternalToken.issue(
                    secret=SHARED_SECRET,
                    tenant_id=str(workspace.tenant_id),
                    user_id="control-plane-validation",
                    request_id=uuid4().hex,
                    scope="mcp:planning",
                )
                transport = StreamableHttpTransport(
                    workspace.mcp_url,
                    headers={"Authorization": f"Bearer {service_token}"},
                )
                async with Client(transport) as client:
                    res = await client.call_tool(
                        "get_validation_report", {"validation_id": validation_id}
                    )
                assert res.is_error is False
                return res.structured_content["artifact_card"]

            auth_card = asyncio.run(read_card())

            completed = [
                item
                for item in events.of_type(SSEEventType.TOOL_CALL_COMPLETED)
                if item["tool_name"] == "submit_experiment_planning_report"
            ][0]["output"]
            assert completed["published"] is True
            assert completed["artifact_card"] == auth_card

            created = events.of_type(SSEEventType.ARTIFACT_CREATED)
            assert len(created) == 1
            event_data = created[0]
            for field in (
                "artifact_id",
                "artifact_type",
                "title",
                "summary",
                "payload",
                "refs",
                "supersedes_artifact_id",
                "revision",
                "validation",
                "validation_state",
            ):
                assert event_data[field] == auth_card[field], f"field {field} differs"

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
                assert (
                    McpValidationAuthorizer().fetch(
                        workspace.tenant_id,
                        UUID(auth_card["validation"]["validation_id"]),
                        "experiment_planning_report",
                    )
                    is not None
                )
                domain_artifact = DjangoArtifactRepository().get(
                    workspace.tenant_id, workspace.session_id, UUID(auth_card["artifact_id"])
                )
                assert domain_artifact is not None

            row = ArtifactRow.objects.using("session").get(id=UUID(auth_card["artifact_id"]))
            assert row.artifact_type == "experiment_planning_report"
            assert row.status == "pending_review"
            assert row.validation_state == "verified"
            assert row.payload == auth_card["payload"]
            assert row.refs == auth_card["refs"]
            assert row.revision == auth_card["revision"]
            assert row.title == auth_card["title"]
            assert row.summary == auth_card["summary"]
            assert row.validation_report == auth_card["validation"]

            serialized = ApiPayloadSerializer().artifact(domain_artifact)
            assert serialized["id"] == auth_card["artifact_id"]
            assert serialized["payload"] == auth_card["payload"]
            assert serialized["refs"] == auth_card["refs"]
            assert serialized["revision"] == auth_card["revision"]
            assert serialized["validation_report"] == auth_card["validation"]
            assert serialized["title"] == auth_card["title"]
            assert serialized["summary"] == auth_card["summary"]

            out_path = os.environ.get("ISSUE200_E2E_ARTIFACT_OUT")
            target = (
                Path(out_path)
                if out_path
                else Path(tempfile.mkdtemp(prefix="sextans-200-e2e-")) / "artifact.json"
            )
            target.write_text(
                json.dumps(
                    {"artifact": serialized, "authoritative_card": auth_card},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(f"\nISSUE200_E2E_ARTIFACT_JSON={target}")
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
            self.env.seed_solve_evidence(workspace, tools, harness, "tc-solve-edit", "run-edit-1")

            _g, events, orch = self.env.make_graph(
                workspace,
                [
                    {
                        "name": "submit_experiment_planning_report",
                        "args": {
                            "report": self.env.report_payload(
                                "tc-solve-edit", "run-edit-1", goal="原始草稿目标"
                            )
                        },
                        "id": "tc-submit-edit",
                    }
                ],
                tools,
            )
            asyncio.run(orch.run(self.env.run_request(workspace), "run-edit"))
            interrupt_id = events.of_type(SSEEventType.INTERRUPT_REQUESTED)[0]["interrupt_id"]
            assert self.env.submission_counts(workspace) == (0, 0, 0)

            edited_report = self.env.report_payload(
                "tc-solve-edit", "run-edit-1", goal="用户确认时编辑后的实验目标"
            )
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
            assert self.env.submission_counts(workspace) == (1, 0, 1)
            created = events.of_type(SSEEventType.ARTIFACT_CREATED)
            assert len(created) == 1
            assert created[0]["payload"]["goal"] == "用户确认时编辑后的实验目标"

            with self.env.settings_overrides(workspace):
                harness.push_and_consume(events.sse_events())
            assert self.env.artifact_row_count(workspace) == 1
        finally:
            harness.close()
            live.stop()

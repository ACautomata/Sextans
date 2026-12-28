from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from http_harness import LiveHttpServer
from numerics.adapter.db.postgres import PostgresRunRepository
from numerics.application.solving.model import RunLifecycle, RunStatus
from numerics.config import Settings
from numerics.main import NumericsApplication
from numerics.worker import WorkerHealthApplication
from pg_support import TempDatabaseInfo, fixture_factory
from runtime.app.declarations.reader import ToolResultReader
from sextans.common import InternalToken
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

SECRET = "solver-pool-e2e-jwt-secret-0123456789abcdef"
WORKER_TOKEN = "solver-pool-e2e-worker-token-0123456789abcdef"


class SolverPoolE2EHarness:
    def __init__(self, database: TempDatabaseInfo, repo: PostgresRunRepository) -> None:
        self.database = database
        self.repo = repo
        self.settings = Settings(
            database_url=database.owner_url,
            internal_jwt_secret=SECRET,
            solver_worker_token=WORKER_TOKEN,
            solver_lease_seconds=2.0,
            solver_reconcile_interval_seconds=0.5,
            solver_delivery_interval_seconds=0.5,
            solver_pool_cpus=4.0,
            solver_pool_memory_mb=8192,
            solver_max_walltime_seconds=30,
            solver_default_walltime_seconds=20,
        )

    def token(self, session_id: str | None = None, role: str = "member") -> str:
        return InternalToken.issue(
            secret=SECRET,
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=session_id or str(uuid4()),
            request_id=str(uuid4()),
            scope="mcp:numerics",
            role=role,
            ttl_seconds=120,
        )

    def client(self, base_url: str, token: str) -> Client:
        return Client(
            StreamableHttpTransport(
                f"{base_url}/mcp",
                headers={"Authorization": f"Bearer {token}"},
            )
        )




class FlakyDeliveryReceiver:
    def __init__(self, posts: list[dict[str, Any]]) -> None:
        self._posts = posts
        self.calls = 0

    async def handle(self, request: Request) -> JSONResponse:
        body = await request.json()
        self.calls += 1
        self._posts.append(body)
        if self.calls == 1:
            return JSONResponse({"error": "temporary"}, status_code=500)
        return JSONResponse(
            {
                "receipt": {
                    "event_id": body["event_id"],
                    "research_task_id": body["research_task_id"],
                    "sequence": 1,
                    "duplicate": False,
                }
            },
            status_code=202,
        )


class TestSolverPoolEndToEnd:
    @pytest.fixture
    async def pg(self) -> AsyncIterator[tuple[SolverPoolE2EHarness, LiveHttpServer, str]]:
        # fixture_factory uses private Postgres in system tmp when not overridden.
        with fixture_factory.migrated_database("solver_e2e") as database:
            repo = PostgresRunRepository(
                database.owner_url, lifecycle=RunLifecycle(), min_size=0
            )
            await repo.open()
            h = SolverPoolE2EHarness(database, repo)
            app = NumericsApplication(h.settings, repository=repo).app
            server = LiveHttpServer(app)
            await server.start()
            try:
                yield h, server, database.owner_url
            finally:
                await server.stop()
                await repo.close()

    async def start_worker(
        self, tmp_path: Path, numerics_url: str, extra_env: dict[str, str] | None = None
    ) -> LiveHttpServer:
        env = {
            "SOLVER_WORKER_TOKEN": WORKER_TOKEN,
            "NUMERICS_INTERNAL_URL": numerics_url,
            "SOLVER_SCRATCH_ROOT": str(tmp_path / f"scratch-{uuid4().hex[:6]}"),
            "SOLVER_LEASE_SECONDS": "2",
            "SOLVER_LONG_POLL_SECONDS": "1",
            **(extra_env or {}),
        }
        worker = LiveHttpServer(WorkerHealthApplication(environ=env).app)
        await worker.start()
        return worker

    async def test_scipy_equation_synchronous_via_real_worker_subprocess(
        self, pg: tuple[SolverPoolE2EHarness, LiveHttpServer, str], tmp_path: Path
    ) -> None:
        h, server, _ = pg
        worker = await self.start_worker(tmp_path, server.base_url)
        try:
            script = (
                "import json\n"
                "from scipy.optimize import brentq\n"
                f"root = brentq(lambda x: x**3 - {2.0}, 0.0, 5.0)\n"
                "with open('result.json', 'w') as f:\n"
                "    json.dump({'metrics': {'root': root}, 'root': root, 'method': 'brentq'}, f)\n"
            )
            async with h.client(server.base_url, h.token()) as client:
                res = await client.call_tool(
                    "solve_model",
                    {
                        "code": script,
                        "params": {"radicand": 2},
                        "timeout": 20,
                        "operation_id": f"scipy-{uuid4().hex[:8]}",
                        "tool_call_id": "tc-scipy-1",
                    },
                )
            assert res.is_error is False
            envelope = ToolResultReader.read(res.structured_content)
            assert envelope is not None
            data = envelope.data
            assert data["ok"] is True
            assert data["run_status"] == "succeeded"
            assert abs(data["metrics"]["root"] - (2 ** (1 / 3))) < 1e-9
            assert abs(data["result"]["root"] - (2 ** (1 / 3))) < 1e-9
            assert data["params"] == {"radicand": 2}
            assert data["mcp_server"] == "numerics"
            assert "pending" not in data
            row = await h.repo.get_by_id(data["run_id"])
            assert row is not None and row.detached is False
            assert row.completion_event_id is None
        finally:
            await worker.stop()

    async def test_short_timeout_detaches_and_background_completes_with_obligation(
        self, pg: tuple[SolverPoolE2EHarness, LiveHttpServer, str], tmp_path: Path
    ) -> None:
        h, server, _ = pg
        worker = await self.start_worker(tmp_path, server.base_url)
        session_id = str(uuid4())
        token = h.token(session_id=session_id)
        try:
            script = (
                "import json, time\n"
                "time.sleep(3.0)\n"
                "open('result.json', 'w').write(json.dumps({'metrics': {'finished': 1.0}}))\n"
            )
            async with h.client(server.base_url, token) as client:
                res = await client.call_tool(
                    "solve_model",
                    {
                        "code": script,
                        "timeout": 1,
                        "run_in_background": False,
                        "operation_id": f"detach-{uuid4().hex[:8]}",
                        "tool_call_id": "tc-detach-1",
                    },
                )
                data = ToolResultReader.read(res.structured_content).data  # type: ignore[union-attr]
                assert data["pending"] is True and data["run_status"] == "running"
                run_id = data["run_id"]

                row = await h.repo.get_by_id(run_id)
                deadline = asyncio.get_running_loop().time() + 20.0
                while (
                    row is not None and row.run_status != RunStatus.SUCCEEDED
                ) and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.2)
                    row = await h.repo.get_by_id(run_id)

                assert row is not None and row.run_status == RunStatus.SUCCEEDED
                assert row.completion_event_id is not None
                assert row.completion_delivered_at is None

                view = await client.call_tool("get_run_result", {"run_id": run_id})
                vdata = ToolResultReader.read(view.structured_content).data  # type: ignore[union-attr]
                assert vdata["run_status"] == "succeeded"
                assert vdata["metrics"] == {"finished": 1.0}
        finally:
            await worker.stop()

    async def test_walltime_hard_kill_and_non_finite_result_status(
        self, pg: tuple[SolverPoolE2EHarness, LiveHttpServer, str], tmp_path: Path
    ) -> None:
        h, server, _ = pg
        worker = await self.start_worker(tmp_path, server.base_url)
        try:
            async with h.client(server.base_url, h.token()) as client:
                inf_loop = "import time\nwhile True:\n    time.sleep(0.1)\n"
                res = await client.call_tool(
                    "solve_model",
                    {
                        "code": inf_loop,
                        "resources": {"walltime_seconds": 1},
                        "timeout": 20,
                        "operation_id": f"wall-{uuid4().hex[:8]}",
                    },
                )
                data = ToolResultReader.read(res.structured_content).data  # type: ignore[union-attr]
                assert data["ok"] is True
                assert data["run_status"] == "timeout"
                assert data["error_kind"] == "timeout"
                assert data["metrics"] is None

                nan_script = (
                    "open('result.json', 'w').write("
                    "'{\"metrics\": {\"bad\": NaN}}')\n"
                )
                res2 = await client.call_tool(
                    "solve_model",
                    {
                        "code": nan_script,
                        "timeout": 20,
                        "operation_id": f"nan-{uuid4().hex[:8]}",
                    },
                )
                data2 = ToolResultReader.read(res2.structured_content).data  # type: ignore[union-attr]
                assert data2["ok"] is True
                assert data2["run_status"] == "failed"
                assert data2["error_kind"] in ("non_finite_value", "invalid_result")
        finally:
            await worker.stop()

    async def test_stopped_worker_lease_reaped_and_stale_complete_rejected(
        self, pg: tuple[SolverPoolE2EHarness, LiveHttpServer, str], tmp_path: Path
    ) -> None:
        h, server, _ = pg
        worker = await self.start_worker(tmp_path, server.base_url)
        script = (
            "import json, time\n"
            "time.sleep(30.0)\n"
            "open('result.json', 'w').write(json.dumps({'metrics': {'never': 1.0}}))\n"
        )
        async with h.client(server.base_url, h.token()) as client:
            res = await client.call_tool(
                "solve_model",
                {
                    "code": script,
                    "run_in_background": True,
                    "operation_id": f"crash-{uuid4().hex[:8]}",
                    "tool_call_id": "tc-crash-1",
                },
            )
        data = ToolResultReader.read(res.structured_content).data  # type: ignore[union-attr]
        run_id = data["run_id"]
        row = await h.repo.get_by_id(run_id)
        deadline = asyncio.get_running_loop().time() + 10.0
        while (row is None or row.run_status != RunStatus.RUNNING) and (
            asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.1)
            row = await h.repo.get_by_id(run_id)
        assert row is not None and row.run_status == RunStatus.RUNNING
        stale_lease = row.lease_id or ""
        stale_worker = row.worker_id or ""

        # Simulate worker container crash (stop worker loop; no heartbeat/completion).
        await worker.stop()

        deadline = asyncio.get_running_loop().time() + 15.0
        while (row is not None and not RunLifecycle.is_terminal(row)) and (
            asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.2)
            row = await h.repo.get_by_id(run_id)
        assert row is not None and row.run_status == RunStatus.FAILED
        assert row.error_kind == "worker_lost"
        assert row.completion_event_id is not None

        async with httpx.AsyncClient(timeout=5.0) as http:
            late = await http.post(
                f"{server.base_url}/internal/worker/complete",
                json={
                    "run_id": run_id,
                    "lease_id": stale_lease,
                    "worker_id": stale_worker,
                    "snapshot": {
                        "run_status": "succeeded",
                        "exit_code": 0,
                        "metrics": {"fake": 1.0},
                    },
                },
                headers={"Authorization": f"Bearer {WORKER_TOKEN}"},
            )
        assert late.status_code == 409
        final = await h.repo.get_by_id(run_id)
        assert final is not None and final.run_status == RunStatus.FAILED

    async def test_worker_subprocess_env_free_of_service_secrets(
        self, pg: tuple[SolverPoolE2EHarness, LiveHttpServer, str], tmp_path: Path
    ) -> None:
        h, server, _ = pg
        worker = await self.start_worker(
            tmp_path,
            server.base_url,
            extra_env={
                "DATABASE_URL": "postgresql://secret-user:secret-pw@postgres:5432/sextans",
                "REDIS_URL": "redis://secret-redis:6379/0",
                "INTERNAL_JWT_SECRET": "super-secret-jwt-value-0123456789",
            },
        )
        try:
            script = (
                "import json, os\n"
                "leaked = sorted(k for k in os.environ if any(s in k for s in "
                "('TOKEN', 'SECRET', 'PASSWORD', 'DATABASE', 'REDIS', 'JWT')))\n"
                "open('result.json', 'w').write(json.dumps("
                "{'metrics': {'leak_count': float(len(leaked))}, 'leaked_keys': leaked}))\n"
            )
            async with h.client(server.base_url, h.token()) as client:
                res = await client.call_tool(
                    "solve_model", {"code": script, "timeout": 20}
                )
            data = ToolResultReader.read(res.structured_content).data  # type: ignore[union-attr]
            assert data["run_status"] == "succeeded"
            assert data["metrics"]["leak_count"] == 0
            assert data["result"]["leaked_keys"] == []
        finally:
            await worker.stop()

    async def test_background_delivery_loop_retries_500_to_receiver_automatically(
        self,
        pg: tuple[SolverPoolE2EHarness, LiveHttpServer, str],
        tmp_path: Path,
    ) -> None:
        h, _, _ = pg
        posts: list[dict[str, Any]] = []

        receiver_state = FlakyDeliveryReceiver(posts)
        receiver_app = Starlette(
            routes=[
                Route(
                    "/internal/research-tasks/{task_id}/events",
                    receiver_state.handle,
                    methods=["POST"],
                )
            ]
        )
        receiver_server = LiveHttpServer(receiver_app)
        await receiver_server.start()

        repo = PostgresRunRepository(
            h.database.owner_url, lifecycle=RunLifecycle(), min_size=0
        )
        await repo.open()
        settings = dc_replace(
            h.settings,
            control_plane_internal_url=receiver_server.base_url,
            solver_delivery_interval_seconds=0.1,
            solver_delivery_base_backoff_seconds=0.2,
            solver_delivery_max_backoff_seconds=0.5,
        )
        server = LiveHttpServer(NumericsApplication(settings, repository=repo).app)
        await server.start()
        worker = await self.start_worker(tmp_path, server.base_url)
        try:
            op_id = f"auto-deliver-{uuid4().hex[:8]}"
            script = (
                "import json\n"
                "open('result.json', 'w').write(json.dumps({'metrics': {'ok': 1.0}}))\n"
            )
            async with h.client(server.base_url, h.token()) as client:
                res = await client.call_tool(
                    "solve_model",
                    {
                        "code": script,
                        "run_in_background": True,
                        "operation_id": op_id,
                        "tool_call_id": "tc-auto-deliver",
                    },
                )
            data = ToolResultReader.read(res.structured_content).data  # type: ignore[union-attr]
            run_id = data["run_id"]

            deadline = asyncio.get_running_loop().time() + 25.0
            row = await repo.get_by_id(run_id)
            while (
                row is not None and row.completion_delivered_at is None
            ) and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.2)
                row = await repo.get_by_id(run_id)

            assert row is not None and row.completion_delivered_at is not None
            assert row.delivery_attempts >= 1
            assert len(posts) >= 2
            assert {p["event_id"] for p in posts} == {row.completion_event_id}
            final_payload = posts[-1]
            assert final_payload["type"] == "mcp.operation.completed"
            assert final_payload["payload"]["operation_id"] == op_id
            assert final_payload["payload"]["tool_call_id"] == "tc-auto-deliver"
            assert final_payload["payload"]["output"]["run_status"] == "succeeded"
            assert "pending" not in final_payload["payload"]["output"]
        finally:
            await worker.stop()
            await server.stop()
            await receiver_server.stop()
            await repo.close()

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from http_harness import LiveHttpServer
from numerics.adapter.solver.pool import WorkerPoolSolverBackend
from numerics.application.solving.model import (
    EffectiveResources,
    NumericalRun,
    ResourcePolicy,
    RunLifecycle,
    RunStatus,
    ValidatedRequest,
)
from numerics.application.solving.use_case import (
    GetRunResultUseCase,
    SolveModelUseCase,
)
from numerics.config import Settings
from numerics.main import NumericsApplication
from numerics.server import NumericsToolbox
from numerics.workerexec.agent import WorkerAgent
from numerics.workerexec.runner import SubprocessJobExecutor
from sextans.common import InternalToken
from solving_fakes import InMemoryRunRepository

SECRET = "worker-coord-test-jwt-secret-0123456789abcdef"
WORKER_TOKEN = "worker-coord-shared-secret-0123456789abcdef"


class WorkerApiHarness:
    def __init__(self, token: str = WORKER_TOKEN) -> None:
        self.repo = InMemoryRunRepository()
        lifecycle = RunLifecycle()
        backend = WorkerPoolSolverBackend(self.repo, lifecycle=lifecycle)
        solve = SolveModelUseCase(
            self.repo, backend, ResourcePolicy(), lifecycle
        )
        get_result = GetRunResultUseCase(self.repo, lifecycle)
        self.settings = Settings(
            database_url="postgresql://mcp_numerics:unused@127.0.0.1:5432/unused",
            internal_jwt_secret=SECRET,
            solver_worker_token=token,
        )
        self.app = NumericsApplication(
            self.settings,
            toolbox=NumericsToolbox(solve, get_result),
            repository=self.repo,
        ).app
        self.base_url = ""

    async def add_queued(
        self, code: str = "x=1", tenant_id: str | None = None
    ) -> NumericalRun:
        now = datetime.now(UTC)
        params = {}
        req = ValidatedRequest(code, params, EffectiveResources(1.0, 1024, 60), 60, False)
        row = NumericalRun(
            id=str(uuid4()),
            operation_id=f"op-{uuid4().hex[:8]}",
            tenant_id=tenant_id or str(uuid4()),
            session_id=str(uuid4()),
            user_id=str(uuid4()),
            actor_kind="main_assistant",
            actor_id="main",
            tool_call_id="tc-1",
            code=code,
            code_sha256=req.code_sha256(),
            params=params,
            params_sha256=req.params_sha256(),
            request_hash=req.request_hash(),
            requested_resources={},
            resources=req.effective_resources,
            walltime_seconds=60,
            created_at=now,
            updated_at=now,
        )
        saved, _ = await self.repo.insert_idempotent(row)
        return saved

    def worker_headers(self, token: str = WORKER_TOKEN) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def user_jwt(self) -> str:
        return InternalToken.issue(
            secret=SECRET,
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            request_id="req-1",
            scope="mcp:numerics",
            session_id=str(uuid4()),
        )


class TestWorkerCoordinationEndpoints:
    @pytest.fixture
    async def harness(self) -> AsyncIterator[WorkerApiHarness]:
        h = WorkerApiHarness()
        server = LiveHttpServer(h.app)
        await server.start()
        h.base_url = server.base_url
        try:
            yield h
        finally:
            await server.stop()

    async def test_rejects_user_jwt_and_missing_and_wrong_worker_token(
        self, harness: WorkerApiHarness
    ) -> None:
        async with httpx.AsyncClient(timeout=5.0) as client:
            for headers in (
                {},
                {"Authorization": f"Bearer {harness.user_jwt()}"},
                harness.worker_headers("wrong-worker-token"),
            ):
                resp = await client.post(
                    f"{harness.base_url}/internal/worker/claim",
                    json={"worker_id": "w1"},
                    headers=headers,
                )
                assert resp.status_code == 401
                hb = await client.post(
                    f"{harness.base_url}/internal/worker/heartbeat",
                    json={"run_id": "x", "lease_id": "y", "worker_id": "w1"},
                    headers=headers,
                )
                assert hb.status_code == 401

    async def test_claim_heartbeat_complete_lifecycle_and_idempotent_retry(
        self, harness: WorkerApiHarness
    ) -> None:
        row = await harness.add_queued(code="print('hi')")
        async with httpx.AsyncClient(timeout=10.0) as client:
            claim = await client.post(
                f"{harness.base_url}/internal/worker/claim",
                json={"worker_id": "w-alpha", "wait_seconds": 0},
                headers=harness.worker_headers(),
            )
            assert claim.status_code == 200
            job = claim.json()["job"]
            assert job["run_id"] == row.id and job["code"] == "print('hi')"
            assert job["lease_id"]
            assert "SOLVER_WORKER_TOKEN" not in str(job)

            # Same worker cannot claim a second job while running.
            again = await client.post(
                f"{harness.base_url}/internal/worker/claim",
                json={"worker_id": "w-alpha", "wait_seconds": 0},
                headers=harness.worker_headers(),
            )
            assert again.status_code == 200 and again.json()["job"] is None

            hb = await client.post(
                f"{harness.base_url}/internal/worker/heartbeat",
                json={
                    "run_id": row.id,
                    "lease_id": job["lease_id"],
                    "worker_id": "w-alpha",
                    "lease_seconds": 30,
                },
                headers=harness.worker_headers(),
            )
            assert hb.status_code == 200 and hb.json()["ok"] is True

            complete_body = {
                "run_id": row.id,
                "lease_id": job["lease_id"],
                "worker_id": "w-alpha",
                "snapshot": {
                    "job_id": row.id,
                    "run_id": row.id,
                    "run_status": "succeeded",
                    "exit_code": 0,
                    "result": {"answer": 42},
                    "metrics": {"answer": 42.0},
                    "stdout": "42\n",
                },
            }
            done = await client.post(
                f"{harness.base_url}/internal/worker/complete",
                json=complete_body,
                headers=harness.worker_headers(),
            )
            assert done.status_code == 200
            assert done.json()["outcome"] == "applied"
            retry = await client.post(
                f"{harness.base_url}/internal/worker/complete",
                json=complete_body,
                headers=harness.worker_headers(),
            )
            assert retry.status_code == 200
            assert retry.json()["outcome"] == "already_terminal"

            bad_lease = await client.post(
                f"{harness.base_url}/internal/worker/complete",
                json={
                    **complete_body,
                    "run_id": (await harness.add_queued()).id,
                    "lease_id": "other-lease",
                },
                headers=harness.worker_headers(),
            )
            assert bad_lease.status_code == 409

    async def test_complete_rejects_non_terminal_and_nan_metrics(
        self, harness: WorkerApiHarness
    ) -> None:
        row = await harness.add_queued()
        async with httpx.AsyncClient(timeout=10.0) as client:
            claim = await client.post(
                f"{harness.base_url}/internal/worker/claim",
                json={"worker_id": "w-b", "wait_seconds": 0},
                headers=harness.worker_headers(),
            )
            lease_id = claim.json()["job"]["lease_id"]
            nonterminal = await client.post(
                f"{harness.base_url}/internal/worker/complete",
                json={
                    "run_id": row.id,
                    "lease_id": lease_id,
                    "worker_id": "w-b",
                    "snapshot": {"run_status": "running"},
                },
                headers=harness.worker_headers(),
            )
            assert nonterminal.status_code == 400

            nan_metric = await client.post(
                f"{harness.base_url}/internal/worker/complete",
                content=b'{"run_id":"%s","lease_id":"%s","worker_id":"w-b","snapshot":{"run_status":"succeeded","metrics":{"x":NaN}}}'
                % (row.id.encode(), lease_id.encode()),
                headers={
                    **harness.worker_headers(),
                    "Content-Type": "application/json",
                },
            )
            assert nan_metric.status_code == 400
            saved = await harness.repo.get_by_id(row.id)
            assert saved is not None and saved.run_status == RunStatus.RUNNING

    async def test_claim_long_poll_bounded_and_empty_worker_token_denies_all(
        self, harness: WorkerApiHarness
    ) -> None:
        start = datetime.now(UTC)
        async with httpx.AsyncClient(timeout=5.0) as client:
            empty = await client.post(
                f"{harness.base_url}/internal/worker/claim",
                json={"worker_id": "w-empty", "wait_seconds": 0.2},
                headers=harness.worker_headers(),
            )
        elapsed = (datetime.now(UTC) - start).total_seconds()
        assert empty.status_code == 200 and empty.json()["job"] is None
        assert 0.15 <= elapsed < 2.0

    async def test_unconfigured_worker_token_rejects_everything(self) -> None:
        h = WorkerApiHarness(token="")
        server = LiveHttpServer(h.app)
        await server.start()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"{server.base_url}/internal/worker/claim",
                    json={"worker_id": "w"},
                    headers={"Authorization": "Bearer x"},
                )
                assert resp.status_code == 401
        finally:
            await server.stop()


class TestWorkerAgentAgainstLiveApi:
    async def test_agent_executes_real_subprocess_and_reports_result(
        self, tmp_path: Path
    ) -> None:
        h = WorkerApiHarness()
        server = LiveHttpServer(h.app)
        await server.start()
        try:
            row = await h.add_queued(
                code=(
                    "import json\n"
                    "metrics = {'squared': 9.0}\n"
                    "open('result.json', 'w').write(json.dumps({'metrics': metrics, 'value': 3}))\n"
                )
            )
            executor = SubprocessJobExecutor(
                scratch_root=tmp_path, base_env={"PATH": "/usr/bin:/bin"}
            )
            agent = WorkerAgent(
                numerics_url=server.base_url,
                worker_token=WORKER_TOKEN,
                worker_id="agent-1",
                executor=executor,
                lease_seconds=10.0,
                long_poll_seconds=0.5,
            )
            async with httpx.AsyncClient(
                base_url=server.base_url,
                headers={"Authorization": f"Bearer {WORKER_TOKEN}"},
                timeout=10.0,
            ) as client:
                handled = await agent.run_once(client)
            assert handled is True
            saved = await h.repo.get_by_id(row.id)
            assert saved is not None
            assert saved.run_status == RunStatus.SUCCEEDED
            assert saved.metrics == {"squared": 9.0}
            assert saved.result["value"] == 3
            assert list(tmp_path.iterdir()) == []
        finally:
            await server.stop()

    async def test_agent_ignores_lost_lease_complete_and_continues(
        self, tmp_path: Path
    ) -> None:
        h = WorkerApiHarness()
        server = LiveHttpServer(h.app)
        await server.start()
        try:
            row = await h.add_queued(code="import time; time.sleep(2.5)\n")

            async def expire_lease_soon() -> None:
                await asyncio.sleep(0.3)
                await h.repo.reconcile_leases(datetime.now(UTC) + timedelta(seconds=30))

            reaper_task = asyncio.create_task(expire_lease_soon())
            executor = SubprocessJobExecutor(
                scratch_root=tmp_path, base_env={"PATH": "/usr/bin:/bin"}
            )
            agent = WorkerAgent(
                numerics_url=server.base_url,
                worker_token=WORKER_TOKEN,
                worker_id="agent-loss",
                executor=executor,
                lease_seconds=30.0,
                long_poll_seconds=0.1,
            )
            async with httpx.AsyncClient(
                base_url=server.base_url,
                headers={"Authorization": f"Bearer {WORKER_TOKEN}"},
                timeout=10.0,
            ) as client:
                handled = await agent.run_once(client)
            await reaper_task
            assert handled is True
            saved = await h.repo.get_by_id(row.id)
            assert saved is not None
            assert saved.run_status == RunStatus.FAILED
            assert saved.error_kind == "worker_lost"
        finally:
            await server.stop()

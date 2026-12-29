from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from http_harness import LiveHttpServer
from numerics.application.solving.model import (
    JobSnapshot,
    ResourcePolicy,
    RunLifecycle,
    RunStatus,
)
from numerics.application.solving.use_case import (
    GetRunResultUseCase,
    SolveModelUseCase,
    SolveRunOptions,
)
from numerics.config import Settings
from numerics.main import NumericsApplication
from numerics.server import (
    GET_RUN_RESULT_ARGS_SCHEMA,
    GET_RUN_RESULT_DESCRIPTION,
    SOLVE_MODEL_ARGS_SCHEMA,
    SOLVE_MODEL_DESCRIPTION,
    NumericsToolbox,
)
from runtime.app.declarations.reader import ToolResultReader
from runtime.app.skills.catalog import ToolCatalog
from sextans.common import InternalToken
from solving_fakes import InMemoryRunRepository, ScriptedSolverBackend

SECRET = "numerics-slice4-test-secret-0123456789abcdef"


class NumericsToolHarness:
    def __init__(
        self,
        succeed_after_polls: int | None = 2,
        succeed_delay_seconds: float | None = None,
    ) -> None:
        lifecycle = RunLifecycle()
        self.repo = InMemoryRunRepository(lifecycle)
        self.backend = ScriptedSolverBackend(
            succeed_after_polls=succeed_after_polls,
            succeed_delay_seconds=succeed_delay_seconds,
        )
        policy = ResourcePolicy(max_cpus=2.0, max_memory_mb=4096, max_walltime_seconds=600)
        solve = SolveModelUseCase(
            self.repo,
            self.backend,
            policy,
            lifecycle,
            SolveRunOptions(poll_interval_seconds=0.02),
        )
        get_result = GetRunResultUseCase(self.repo, lifecycle)
        self.toolbox = NumericsToolbox(solve, get_result)
        self.settings = Settings(
            database_url="postgresql://mcp_numerics:unused@127.0.0.1:5432/unused",
            internal_jwt_secret=SECRET,
            required_scope="mcp:numerics",
        )

    def token(
        self,
        scope: str = "mcp:numerics",
        role: str = "member",
        session_id: str | None = None,
        tenant_id: str | None = None,
        **extra: Any,
    ) -> str:
        kwargs: dict[str, Any] = {}
        if session_id is not None:
            kwargs["session_id"] = session_id
        elif "omit_session" not in extra:
            kwargs["session_id"] = str(uuid4())
        extra.pop("omit_session", None)
        return InternalToken.issue(
            secret=SECRET,
            tenant_id=tenant_id or str(uuid4()),
            user_id=str(uuid4()),
            request_id=str(uuid4()),
            scope=scope,
            role=role,
            ttl_seconds=120,
            **kwargs,
            **extra,
        )

    def client(self, token: str) -> Client:
        return Client(
            StreamableHttpTransport(
                f"{self.base_url}/mcp",
                headers={"Authorization": f"Bearer {token}"},
            )
        )

    base_url = ""


class TestSolveModelMcpContract:
    @pytest.fixture
    async def harness(self) -> AsyncIterator[NumericsToolHarness]:
        h = NumericsToolHarness(succeed_after_polls=2)
        app = NumericsApplication(h.settings, toolbox=h.toolbox).app
        server = LiveHttpServer(app)
        await server.start()
        h.base_url = server.base_url
        try:
            yield h
        finally:
            await server.stop()

    def unwrap_data(self, result: Any) -> dict[str, Any]:
        assert result.is_error is False
        envelope = ToolResultReader.read(result.structured_content)
        assert envelope is not None
        return envelope.data

    async def test_schemas_descriptions_and_catalog_entries_match(
        self, harness: NumericsToolHarness
    ) -> None:
        async with harness.client(harness.token()) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        assert set(tools) == {"solve_model", "get_run_result"}
        solve_tool = tools["solve_model"]
        assert solve_tool.description == SOLVE_MODEL_DESCRIPTION
        assert solve_tool.description == SOLVE_MODEL_DESCRIPTION
        schema = solve_tool.input_schema
        assert schema == SOLVE_MODEL_ARGS_SCHEMA
        assert schema["additionalProperties"] is False
        assert schema["required"] == ["code"]
        assert schema["properties"]["timeout"]["minimum"] == 1
        assert schema["properties"]["timeout"]["maximum"] == 120
        assert schema["properties"]["timeout"]["default"] == 60
        assert "operation_id" in schema["properties"]
        assert "tool_call_id" in schema["properties"]
        assert set(schema["properties"]["resources"]["properties"]) == {
            "cpus",
            "memory_mb",
            "walltime_seconds",
            "queue",
        }

        get_tool = tools["get_run_result"]
        assert get_tool.description == GET_RUN_RESULT_DESCRIPTION
        assert get_tool.input_schema == GET_RUN_RESULT_ARGS_SCHEMA
        assert get_tool.input_schema["additionalProperties"] is False
        assert get_tool.input_schema["required"] == ["run_id"]
        assert "wait_seconds" not in get_tool.input_schema["properties"]

        catalog = ToolCatalog.default()
        solve_entry = catalog.get("solve_model")
        assert solve_entry is not None
        assert solve_entry.mcp_server == "numerics"
        assert solve_entry.side_effecting is True
        assert solve_entry.description == solve_tool.description == SOLVE_MODEL_DESCRIPTION
        assert solve_entry.args_schema == solve_tool.input_schema == SOLVE_MODEL_ARGS_SCHEMA

        get_entry = catalog.get("get_run_result")
        assert get_entry is not None
        assert get_entry.mcp_server == "numerics"
        assert get_entry.side_effecting is False
        assert get_entry.description == get_tool.description == GET_RUN_RESULT_DESCRIPTION
        assert get_entry.args_schema == get_tool.input_schema == GET_RUN_RESULT_ARGS_SCHEMA
        assert "cancel_job" not in catalog.names()

    async def test_wrong_scope_and_missing_token_return_401(
        self, harness: NumericsToolHarness
    ) -> None:
        async with httpx.AsyncClient(timeout=5.0) as http:
            for auth in (
                {},
                {"Authorization": f"Bearer {harness.token(scope='mcp:planning')}"},
            ):
                resp = await http.post(
                    f"{harness.base_url}/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "probe", "version": "0"},
                        },
                    },
                    headers={
                        "Accept": "application/json, text/event-stream",
                        **auth,
                    },
                )
                assert resp.status_code == 401

    async def test_viewer_and_missing_session_claim_forbidden(
        self, harness: NumericsToolHarness
    ) -> None:
        async with harness.client(harness.token(role="viewer")) as client:
            res = await client.call_tool("solve_model", {"code": "x=1"})
        assert res.structured_content["ok"] is False
        assert res.structured_content["error"]["code"] == "FORBIDDEN"

        no_session = harness.token(omit_session=True)
        async with harness.client(no_session) as client:
            res2 = await client.call_tool("solve_model", {"code": "x=1"})
            res3 = await client.call_tool("get_run_result", {"run_id": str(uuid4())})
        assert res2.structured_content["error"]["code"] == "FORBIDDEN"
        assert res3.structured_content["error"]["code"] == "FORBIDDEN"

    async def test_invalid_timeout_nan_and_capacity_envelopes(
        self, harness: NumericsToolHarness
    ) -> None:
        async with harness.client(harness.token()) as client:
            for timeout in (0, 121):
                res = await client.call_tool(
                    "solve_model", {"code": "x=1", "timeout": timeout}
                )
                assert res.structured_content["ok"] is False
                assert res.structured_content["error"]["code"] == "INVALID_INPUT"
                assert res.structured_content["error"]["retryable"] is False

            nan_res = await client.call_tool(
                "solve_model",
                {"code": "x=1", "params": {"value": float("nan")}},
            )
            assert nan_res.structured_content["ok"] is False
            assert nan_res.structured_content["error"]["code"] == "INVALID_INPUT"

            cap_res = await client.call_tool(
                "solve_model",
                {"code": "x=1", "resources": {"cpus": 128}},
            )
            err = cap_res.structured_content["error"]
            assert cap_res.structured_content["ok"] is False
            assert err["code"] == "INVALID_INPUT"
            assert err["details"]["category"] == "resource_exceeds_pool_capacity"

    async def test_foreground_success_envelope_and_params_echo(
        self, harness: NumericsToolHarness
    ) -> None:
        token = harness.token()
        async with harness.client(token) as client:
            res = await client.call_tool(
                "solve_model",
                {
                    "code": "import numpy as np\nprint(float(np.sqrt(4)))\n",
                    "params": {"degree": 2},
                    "timeout": 10,
                    "operation_id": "op-mcp-ok",
                    "tool_call_id": "tc-mcp-ok",
                },
            )
        data = self.unwrap_data(res)
        assert data["run_status"] == "succeeded"
        assert data["mcp_server"] == "numerics"
        assert data["tool_name"] == "solve_model"
        assert data["result_kind"] == "solver"
        assert data["params"] == {"degree": 2}
        assert data["metrics"] == {"root": 2.0}
        assert data["operation_id"] == "op-mcp-ok"
        assert data["tool_call_id"] == "tc-mcp-ok"
        assert "pending" not in data
        assert harness.backend.submitted_specs[0].detached is False

    async def test_background_pending_then_get_run_result_and_nonblocking(
        self, harness: NumericsToolHarness
    ) -> None:
        h_slow = NumericsToolHarness(succeed_after_polls=4)
        server = LiveHttpServer(
            NumericsApplication(h_slow.settings, toolbox=h_slow.toolbox).app
        )
        await server.start()
        h_slow.base_url = server.base_url
        try:
            session_id = str(uuid4())
            tenant_id = str(uuid4())
            token = h_slow.token(session_id=session_id, tenant_id=tenant_id)
            async with h_slow.client(token) as client:
                res = await client.call_tool(
                    "solve_model",
                    {
                        "code": "import time; time.sleep(2)",
                        "run_in_background": True,
                        "operation_id": "op-bg-mcp",
                        "tool_call_id": "tc-bg-mcp",
                    },
                )
                data = self.unwrap_data(res)
                assert data["pending"] is True
                assert data["run_status"] == "running"
                assert data["operation_id"] == "op-bg-mcp"

                t0 = time.monotonic()
                view_res = await client.call_tool(
                    "get_run_result", {"run_id": data["run_id"]}
                )
                assert time.monotonic() - t0 < 1.0
                view = self.unwrap_data(view_res)
                assert "pending" not in view

                claimed = await h_slow.repo.claim_next("worker-a", 30.0, datetime.now(UTC))
                assert claimed is not None and claimed.id == data["run_id"]
                mid_res = await client.call_tool(
                    "get_run_result", {"run_id": data["run_id"]}
                )
                mid_view = self.unwrap_data(mid_res)
                assert mid_view["run_status"] == "running"
                assert "pending" not in mid_view

                await h_slow.repo.complete_from_worker(
                    claimed.id,
                    claimed.lease_id or "",
                    "worker-a",
                    JobSnapshot(
                        job_id=claimed.id,
                        run_id=claimed.id,
                        run_status=RunStatus.SUCCEEDED,
                        exit_code=0,
                        result={"root": 2.0},
                        metrics={"root": 2.0},
                    ),
                    datetime.now(UTC),
                )
                final_res = await client.call_tool(
                    "get_run_result", {"run_id": data["run_id"]}
                )
                final_view = self.unwrap_data(final_res)
                assert final_view["run_status"] == "succeeded"
                assert final_view["metrics"] == {"root": 2.0}
                assert "pending" not in final_view

                foreign = h_slow.token()
                async with h_slow.client(foreign) as other:
                    nf = await other.call_tool(
                        "get_run_result", {"run_id": data["run_id"]}
                    )
                    assert nf.structured_content["ok"] is False
                    assert nf.structured_content["error"]["code"] == "NOT_FOUND"
                missing = await client.call_tool(
                    "get_run_result", {"run_id": str(uuid4())}
                )
                assert missing.structured_content["error"]["code"] == "NOT_FOUND"
        finally:
            await server.stop()

    async def test_idempotent_replay_and_conflict_envelope(
        self, harness: NumericsToolHarness
    ) -> None:
        async with harness.client(harness.token()) as client:
            args = {
                "code": "print('hello')",
                "params": {"k": 1},
                "run_in_background": True,
                "operation_id": "op-mcp-idem",
            }
            first = self.unwrap_data(await client.call_tool("solve_model", args))
            second = self.unwrap_data(await client.call_tool("solve_model", args))
            assert first["run_id"] == second["run_id"]
            assert len(harness.backend.submitted_specs) == 1

            conflict = await client.call_tool(
                "solve_model", {**args, "params": {"k": 2}}
            )
            assert conflict.structured_content["ok"] is False
            err = conflict.structured_content["error"]
            assert err["code"] == "INVALID_INPUT"
            assert err["details"]["category"] == "idempotency_conflict"
            assert len(harness.backend.submitted_specs) == 1

    async def test_upstream_unavailable_envelope_is_retryable(self) -> None:
        h_fail = NumericsToolHarness(succeed_after_polls=1)
        h_fail.backend.fail_submit_with = ConnectionError("db pool unavailable")
        server = LiveHttpServer(
            NumericsApplication(h_fail.settings, toolbox=h_fail.toolbox).app
        )
        await server.start()
        h_fail.base_url = server.base_url
        try:
            async with h_fail.client(h_fail.token()) as client:
                res = await client.call_tool("solve_model", {"code": "x=1"})
            assert res.structured_content["ok"] is False
            err = res.structured_content["error"]
            assert err["code"] == "UPSTREAM_UNAVAILABLE"
            assert err["retryable"] is True
        finally:
            await server.stop()

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastmcp import Client
from numerics.config import Settings as NumericsSettings
from numerics.server import NumericsMcpServer, NumericsToolbox
from runtime.app.artifacts import ArtifactPublisher
from runtime.app.config import Settings
from runtime.app.execution.tool_calls import ToolCallRunner
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from runtime.app.tools import ToolContext
from sextans.contracts import MCPErrorCode, MCPErrorEnvelope, ReviewDecision, ToolResultEnvelope

BASE_ENV = {
    "INTERNAL_JWT_SECRET": "issue198-secret",
    "ALLOW_DEV_DEFAULTS": "true",
    "LLM_PROVIDER": "scripted",
}
MCP_SECRET = "issue198-mcp-secret-0123456789abcdef"


class SpyMcpTransport:
    """Scriptable FastMCP transport double injected through client_factory."""

    def __init__(self, script: list[Any] | None = None) -> None:
        self.script: list[Any] = list(script or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> SpyMcpTransport:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def call_tool_mcp(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, dict(args)))
        item = self.script.pop(0) if self.script else ToolResultEnvelope.wrap(
            {"ok": True, "mcp_server": "numerics"}
        ).model_dump(mode="json")
        if inspect.isawaitable(item):
            item = await item
        return SimpleNamespace(
            is_error=False,
            structured_content=item,
            meta=None,
            content=[SimpleNamespace(text=json.dumps(item, ensure_ascii=False))],
        )


class SpyMcpClientFactory:
    """McpClientFactory seam returning one shared SpyMcpTransport."""

    def __init__(self, transport: SpyMcpTransport) -> None:
        self.transport = transport

    def __call__(self, server: McpServerConfig, token: str) -> SpyMcpTransport:
        return self.transport


class TestSolverCatalogContract:
    async def test_catalog_matches_fastmcp_tools_list_schema_and_description(self) -> None:
        settings = NumericsSettings(
            database_url="postgresql://u:p@127.0.0.1:57499/unused",
            internal_jwt_secret=MCP_SECRET,
            required_scope="mcp:numerics",
        )
        mcp = NumericsMcpServer(settings, NumericsToolbox(None, None)).build()
        async with Client(mcp) as client:
            fastmcp_tools = {tool.name: tool for tool in await client.list_tools()}

        catalog = ToolCatalog.default()
        solve = catalog.get("solve_model")
        assert solve is not None
        assert solve.mcp_server == "numerics"
        assert solve.side_effecting is True
        assert solve.description == fastmcp_tools["solve_model"].description
        assert solve.args_schema == fastmcp_tools["solve_model"].input_schema
        assert solve.args_schema["required"] == ["code"]
        assert solve.args_schema["additionalProperties"] is False
        assert solve.args_schema["properties"]["timeout"]["default"] == 60
        assert solve.args_schema["properties"]["timeout"]["maximum"] == 120
        for key in ("operation_id", "tool_call_id"):
            assert solve.args_schema["properties"][key] == {"type": "string"}
        # Description explicitly warns against polling get_run_result while backgrounded.
        assert "get_run_result" in solve.description
        assert "不要反复调用" in solve.description

        get_tool = catalog.get("get_run_result")
        assert get_tool is not None
        assert get_tool.mcp_server == "numerics"
        assert get_tool.side_effecting is False
        assert get_tool.description == fastmcp_tools["get_run_result"].description
        assert get_tool.args_schema == fastmcp_tools["get_run_result"].input_schema
        assert get_tool.args_schema["required"] == ["run_id"]

        # Report tools are published by #200; internal lookup tools never enter the catalog.
        for name in ("get_validation_report", "cancel_job"):
            assert catalog.get(name) is None
        for name in (
            "submit_experiment_planning_report",
            "validate_experiment_planning_report",
            "search_experiment_planning_reports",
        ):
            assert catalog.get(name) is not None

    def test_skill_guidance_covers_smoke_formal_wakeup_and_no_polling(self) -> None:
        skill = SkillRegistry.default().get("numerical_modeling")
        assert skill is not None
        assert skill.bound_tools == (
            "Bash",
            "solve_model",
            "get_run_result",
            "validate_experiment_planning_report",
            "search_experiment_planning_reports",
            "submit_experiment_planning_report",
        )
        text = skill.instructions
        for phrase in (
            "solve_model",
            "get_run_result",
            "Bash",
            "walltime_seconds",
            "tool_call_id",
            "run_id",
            "params",
            "run_status",
            "轮询",
        ):
            assert phrase in text
        assert "绝不反复调用 `get_run_result` 轮询" in text

    def test_runtime_deployment_source_does_not_import_numerics_or_planning(self) -> None:
        runtime_root = Path(__file__).resolve().parents[1] / "runtime"
        forbidden = ("numerics", "planning")
        for path in runtime_root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for pkg in forbidden:
                assert f"import {pkg}" not in text, f"{path} imports {pkg}"
                assert f"from {pkg}" not in text, f"{path} imports {pkg}"

    async def test_argument_schema_rule_accepts_solve_and_rejects_out_of_range(self) -> None:
        catalog = ToolCatalog.default()
        skills = SkillRegistry.default()
        rules = DeterministicReviewRules.default(skills, catalog)
        policy = ReviewPolicy(rules)

        context = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            active_skills=("numerical_modeling",),
        )
        return await self._check_solve_rules(policy, context)

    async def _check_solve_rules(self, policy: ReviewPolicy, context: ReviewContext) -> Any:
        valid = await policy.review(
            ReviewRequest(
                "call-arg",
                "solve_model",
                {
                    "code": "import json\nprint(json.dumps({'x': 1}))",
                    "params": {"alpha": 1.5},
                    "resources": {"cpus": 1, "memory_mb": 1024, "walltime_seconds": 60},
                    "timeout": 120,
                    "operation_id": "forged-op",
                    "tool_call_id": "forged-call",
                },
            ),
            context,
        )
        assert valid.decision == ReviewDecision.ALLOW

        for bad in (
            {"code": "", "params": {}},
            {"code": "print(1)", "timeout": 0},
            {"code": "print(1)", "timeout": 121},
            {"code": "print(1)", "workspace_id": "other"},
            {"code": "print(1)", "session_id": "other"},
            {"code": "print(1)", "tenant_id": "other"},
        ):
            outcome = await policy.review(
                ReviewRequest("call-arg", "solve_model", bad), context
            )
            assert outcome.decision == ReviewDecision.DENY
            assert outcome.rule == "argument_schema"
        return valid

    def make_mcp_tool(
        self, name: str, side_effecting: bool, script: list[Any] | None = None
    ) -> tuple[McpTool, SpyMcpTransport]:
        server = McpServerConfig(
            name="numerics",
            url="http://numerics.internal:8014/mcp",
            scope="mcp:numerics",
            timeout_seconds=125.0,
            call_budget_seconds=130.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
        )
        transport = SpyMcpTransport(script)
        client = McpToolClient(
            server, MCP_SECRET, client_factory=SpyMcpClientFactory(transport)
        )
        return (
            McpTool(
                client,
                name,
                input_schema=ToolCatalog.default().schema_for(name),
                side_effecting=side_effecting,
            ),
            transport,
        )

    def tool_context(self, tool_call_id: str) -> ToolContext:
        return ToolContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id="sess-198",
            request_id="req-198",
            tool_call_id=tool_call_id,
        )

    async def test_solve_model_args_override_and_replay_safe_retry(self) -> None:
        retry_envelope = MCPErrorEnvelope.failure(
            MCPErrorCode.UPSTREAM_UNAVAILABLE, "数值计算服务暂不可用", retryable=True
        )
        ok_envelope = ToolResultEnvelope.wrap(
            {"ok": True, "mcp_server": "numerics", "run_status": "succeeded"}
        ).model_dump(mode="json")
        tool, transport = self.make_mcp_tool("solve_model", True, [retry_envelope, ok_envelope])
        context = self.tool_context("call-solve-1")
        result = await tool.invoke(
            {"code": "print(1)", "operation_id": "forged", "tool_call_id": "forged"},
            context,
        )
        assert result["data"]["run_status"] == "succeeded"
        # side_effecting=True only retries because injected operation_id makes it replay-safe.
        assert len(transport.calls) == 2
        sent = transport.calls[0][1]
        assert sent["operation_id"] == "sess-198:call-solve-1"
        assert sent["tool_call_id"] == "call-solve-1"

    async def test_args_injection_matrix_for_all_four_tools(self) -> None:
        cases = [
            ("solve_model", True, True),
            ("submit_experiment_planning_report", True, True),
            ("get_run_result", False, True),
            ("validate_experiment_planning_report", False, True),
        ]
        for name, injects_op, injects_tc in cases:
            tool, transport = self.make_mcp_tool(name, injects_op, [])
            context = self.tool_context(f"tc-{name}")
            await tool.invoke(
                {"operation_id": "fake-op", "tool_call_id": "fake-tc"}, context
            )
            sent = transport.calls[0][1]
            assert sent["tool_call_id"] == (f"tc-{name}" if injects_tc else "fake-tc")
            if injects_op:
                assert sent["operation_id"] == f"sess-198:tc-{name}"
            elif name == "validate_experiment_planning_report":
                # validate must never get a runtime operation_id override.
                assert sent["operation_id"] == "fake-op"
            else:
                # get_run_result must never get a runtime operation_id override either.
                assert sent["operation_id"] == "fake-op"

    async def test_get_run_result_and_validate_do_not_inject_operation_id_when_absent(self) -> None:
        for name in ("get_run_result", "validate_experiment_planning_report"):
            tool, transport = self.make_mcp_tool(name, False, [])
            context = self.tool_context(f"tc-{name}")
            await tool.invoke({}, context)
            sent = transport.calls[0][1]
            assert sent == {"tool_call_id": f"tc-{name}"}

    def test_numerics_outer_budget_131_and_others_41_and_runner_timeout(self) -> None:
        settings = Settings.from_env(dict(BASE_ENV))
        clients = {
            config.name: McpToolClient(config, MCP_SECRET)
            for config in settings.mcp_server_configs()
        }
        numerics_tool = McpTool(
            clients["numerics"], "solve_model", side_effecting=True
        )
        get_tool = McpTool(clients["numerics"], "get_run_result", side_effecting=False)
        planning_tool = McpTool(
            clients["planning"], "validate_experiment_planning_report", side_effecting=False
        )
        compound_tool = McpTool(clients["compound"], "search_compounds", side_effecting=False)

        assert numerics_tool.timeout_seconds == 131.0
        assert get_tool.timeout_seconds == 131.0
        assert planning_tool.timeout_seconds == 41.0
        assert compound_tool.timeout_seconds == 41.0

        runner = ToolCallRunner(
            {"solve_model": numerics_tool},
            ArtifactPublisher(),
            10.0,
        )
        assert runner.timeout_for(numerics_tool) == 131.0
        assert runner.timeout_for(compound_tool) == 41.0
        assert 120.0 < 131.0 < settings.run_timeout_seconds

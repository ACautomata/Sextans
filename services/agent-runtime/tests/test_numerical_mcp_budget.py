from __future__ import annotations

import pytest
from runtime.app.config import Settings
from runtime.app.mcp.client import (
    McpCallBudgetConfigError,
    McpServerConfig,
    McpTool,
    McpToolClient,
)
from runtime.app.skills.catalog import ToolCatalog

BASE_ENV = {
    "INTERNAL_JWT_SECRET": "injected-secret",
    "ALLOW_DEV_DEFAULTS": "true",
    "LLM_PROVIDER": "scripted",
}

EXISTING_SERVERS = (
    "compound",
    "properties",
    "knowledge",
    "formulation",
    "collaboration",
    "templates",
    "memory",
)

NEW_TOOL_NAMES = (
    "submit_experiment_planning_report",
    "validate_experiment_planning_report",
    "search_experiment_planning_reports",
    "get_validation_report",
)


class TestNumericalMcpBudgetConfig:
    def settings(self, extra: dict[str, str] | None = None) -> Settings:
        return Settings.from_env({**BASE_ENV, **(extra or {})})

    def server_map(self, settings: Settings) -> dict[str, McpServerConfig]:
        return {config.name: config for config in settings.mcp_server_configs()}

    def test_default_numerics_and_planning_budgets_and_scopes(self) -> None:
        settings = self.settings()
        assert settings.mcp_numerics_timeout_seconds == 125.0
        assert settings.mcp_numerics_call_budget_seconds == 130.0
        assert settings.mcp_planning_timeout_seconds == 10.0
        assert settings.mcp_numerics_scope == "mcp:numerics"
        assert settings.mcp_planning_scope == "mcp:planning"
        assert settings.mcp_numerics_url.endswith("/mcp")
        assert settings.mcp_planning_url.endswith("/mcp")

        configs = self.server_map(settings)
        assert len(configs) == 9
        for name in EXISTING_SERVERS:
            assert name in configs

        numerics = configs["numerics"]
        assert numerics.timeout_seconds == 125.0
        assert numerics.call_budget_seconds == 130.0
        assert numerics.scope == "mcp:numerics"
        assert numerics.url == settings.mcp_numerics_url

        planning = configs["planning"]
        assert planning.timeout_seconds == 10.0
        assert planning.call_budget_seconds == 40.0
        assert planning.scope == "mcp:planning"
        assert planning.url == settings.mcp_planning_url

        # Existing server timeouts and global budget are unchanged.
        assert configs["properties"].timeout_seconds == 30.0
        assert configs["knowledge"].timeout_seconds == 35.0
        for name in ("compound", "formulation", "collaboration", "templates", "memory"):
            assert configs[name].timeout_seconds == 10.0
        for name in EXISTING_SERVERS:
            assert configs[name].call_budget_seconds == 40.0

    def test_outer_tool_timeout_chain_wraps_without_preempting_server_budget(self) -> None:
        settings = self.settings()
        configs = self.server_map(settings)
        numerics_client = McpToolClient(configs["numerics"], "secret")
        planning_client = McpToolClient(configs["planning"], "secret")
        compound_client = McpToolClient(configs["compound"], "secret")

        assert numerics_client.call_budget_seconds == 131.0
        assert McpTool(numerics_client, "solve_model").timeout_seconds == 131.0
        planning_tool = McpTool(planning_client, "validate_experiment_planning_report")
        assert planning_tool.timeout_seconds == 41.0
        assert McpTool(compound_client, "query_compounds").timeout_seconds == 41.0
        assert 120.0 < numerics_client.call_budget_seconds < settings.run_timeout_seconds

    def test_numerics_budget_is_independent_of_global_mcp_overrides(self) -> None:
        settings = self.settings(
            {
                "MCP_TIMEOUT_SECONDS": "18",
                "MCP_CALL_BUDGET_SECONDS": "50",
            }
        )
        configs = self.server_map(settings)
        assert configs["numerics"].timeout_seconds == 125.0
        assert configs["numerics"].call_budget_seconds == 130.0
        assert configs["planning"].call_budget_seconds == 50.0

    def test_env_overrides_for_numerics_and_planning(self) -> None:
        settings = self.settings(
            {
                "MCP_NUMERICS_URL": "http://numerics.internal:8014/mcp",
                "MCP_NUMERICS_SCOPE": "mcp:numerics:custom",
                "MCP_NUMERICS_TIMEOUT_SECONDS": "118",
                "MCP_NUMERICS_CALL_BUDGET_SECONDS": "122",
                "MCP_PLANNING_URL": "http://planning.internal:8015/mcp",
                "MCP_PLANNING_SCOPE": "mcp:planning:custom",
                "MCP_PLANNING_TIMEOUT_SECONDS": "12",
            }
        )
        configs = self.server_map(settings)
        assert configs["numerics"].url == "http://numerics.internal:8014/mcp"
        assert configs["numerics"].scope == "mcp:numerics:custom"
        assert configs["numerics"].timeout_seconds == 118.0
        assert configs["numerics"].call_budget_seconds == 122.0
        assert configs["planning"].url == "http://planning.internal:8015/mcp"
        assert configs["planning"].scope == "mcp:planning:custom"
        assert configs["planning"].timeout_seconds == 12.0

    @pytest.mark.parametrize(
        ("environ", "expected"),
        [
            ({"MCP_NUMERICS_CALL_BUDGET_SECONDS": "120"}, "call_budget_seconds"),
            ({"MCP_NUMERICS_TIMEOUT_SECONDS": "0"}, "timeout_seconds"),
            ({"MCP_NUMERICS_TIMEOUT_SECONDS": "nan"}, "timeout_seconds"),
            ({"MCP_NUMERICS_CALL_BUDGET_SECONDS": "inf"}, "call_budget_seconds"),
            (
                {"MCP_NUMERICS_CALL_BUDGET_SECONDS": "299"},
                "MCP_NUMERICS_CALL_BUDGET_SECONDS",
            ),
            (
                {
                    "MCP_NUMERICS_CALL_BUDGET_SECONDS": "140",
                    "RUN_TIMEOUT_SECONDS": "141",
                },
                "MCP_NUMERICS_CALL_BUDGET_SECONDS",
            ),
        ],
    )
    def test_invalid_numerics_budget_fails_startup_validation(
        self, environ: dict[str, str], expected: str
    ) -> None:
        with pytest.raises(McpCallBudgetConfigError, match=expected):
            self.settings(environ)

    def test_tool_catalog_registers_only_solver_tools_from_numerics(self) -> None:
        catalog = ToolCatalog.default()
        names = catalog.names()
        for tool_name in NEW_TOOL_NAMES[:3]:
            assert tool_name in names
            definition = catalog.get(tool_name)
            assert definition is not None
            assert definition.mcp_server == "planning"
        assert catalog.get("get_validation_report") is None
        solve = catalog.get("solve_model")
        assert solve is not None
        assert solve.mcp_server == "numerics"
        assert solve.side_effecting is True
        get_result = catalog.get("get_run_result")
        assert get_result is not None
        assert get_result.mcp_server == "numerics"
        assert get_result.side_effecting is False
        numerics_tools = {name for name in names if catalog.mcp_server_for(name) == "numerics"}
        assert numerics_tools == {"solve_model", "get_run_result"}
        servers = {catalog.mcp_server_for(name) for name in names}
        assert "numerics" in servers
        assert "planning" in servers

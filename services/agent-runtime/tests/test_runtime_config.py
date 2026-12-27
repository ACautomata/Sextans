from __future__ import annotations

import pytest
from knowledge.config import RetrievalSettings
from psycopg.conninfo import conninfo_to_dict
from runtime.app.config import Settings
from runtime.app.context import ContextBudgetConfigError
from runtime.app.mcp.client import McpCallBudgetConfigError
from sextans.llm.provider import ModelPurpose


class TestRuntimeConfig:
    def make_settings(self, database_url: str) -> Settings:
        return Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "injected-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                "DATABASE_URL": database_url,
            }
        )

    def test_conninfo_preserves_special_characters_in_credentials(self) -> None:
        settings = self.make_settings(
            "postgresql://user%20name:p%27a%40ss%3Bword@db.internal:5433/sextans"
        )
        params = conninfo_to_dict(settings.conninfo("runtime_checkpoint"))
        assert params["host"] == "db.internal"
        assert params["port"] == "5433"
        assert params["dbname"] == "sextans"
        assert params["user"] == "user name"
        assert params["password"] == "p'a@ss;word"
        assert params["options"] == "-c search_path=runtime_checkpoint"

    def test_conninfo_defaults_port_and_scopes_search_path(self) -> None:
        settings = self.make_settings("postgresql://agent_runtime:pw@localhost/sextans")
        params = conninfo_to_dict(settings.conninfo("runtime_checkpoint"))
        assert params["port"] == "5432"
        assert params["user"] == "agent_runtime"
        assert params["password"] == "pw"
        assert params["options"] == "-c search_path=runtime_checkpoint"

    def test_single_llm_request_timeout_and_run_timeout_parse_independently(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "injected-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                "LLM_TIMEOUT_SECONDS": "12",
                "RUN_TIMEOUT_SECONDS": "240",
            }
        )
        assert settings.llm.endpoint(ModelPurpose.AGENT_MAIN).timeout_seconds == 12.0
        assert settings.run_timeout_seconds == 240.0

    def test_default_run_timeout_is_independent_from_default_llm_request_timeout(self) -> None:
        settings = self.make_settings("postgresql://agent_runtime:pw@localhost/sextans")
        assert settings.llm.endpoint(ModelPurpose.AGENT_MAIN).timeout_seconds == 60.0
        assert settings.run_timeout_seconds == 300.0

    def test_default_knowledge_mcp_timeout_covers_agentic_fallback_budget(self) -> None:
        settings = self.make_settings("postgresql://agent_runtime:pw@localhost/sextans")
        assert settings.mcp_knowledge_timeout_seconds > 30.0

    def test_default_mcp_call_budget_coordinates_knowledge_timeout_and_fallback_budget(
        self,
    ) -> None:
        settings = self.make_settings("postgresql://agent_runtime:pw@localhost/sextans")
        fallback_budget = RetrievalSettings().fallback_budget_seconds
        assert fallback_budget == 30.0
        assert settings.mcp_knowledge_timeout_seconds == 35.0
        assert settings.mcp_call_budget_seconds == 40.0
        assert fallback_budget < settings.mcp_knowledge_timeout_seconds
        assert settings.mcp_knowledge_timeout_seconds <= settings.mcp_call_budget_seconds
        assert settings.mcp_call_budget_seconds < settings.run_timeout_seconds
        assert settings.mcp_max_retries == 2

    def test_mcp_call_budget_parses_from_env(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "injected-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                "MCP_CALL_BUDGET_SECONDS": "45",
            }
        )
        assert settings.mcp_call_budget_seconds == 45.0

    def test_rejects_mcp_call_budget_below_server_timeout_or_run_timeout(self) -> None:
        base = {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
        }
        with pytest.raises(McpCallBudgetConfigError, match="call_budget_seconds"):
            Settings.from_env({**base, "MCP_CALL_BUDGET_SECONDS": "20"})
        with pytest.raises(McpCallBudgetConfigError, match="RUN_TIMEOUT_SECONDS"):
            Settings.from_env({**base, "MCP_CALL_BUDGET_SECONDS": "300"})
        with pytest.raises(McpCallBudgetConfigError, match="max_retries"):
            Settings.from_env({**base, "MCP_MAX_RETRIES": "11"})
        with pytest.raises(McpCallBudgetConfigError, match="timeout_seconds"):
            Settings.from_env({**base, "MCP_TIMEOUT_SECONDS": "0"})

class TestHandoffDraftBudgetConfig:
    def make_settings(self, environ: dict[str, str]) -> Settings:
        return Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "injected-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                **environ,
            }
        )

    def test_draft_budget_defaults_to_window_minus_output_reserve(self) -> None:
        settings = self.make_settings({})
        assert settings.handoff_draft_max_tokens is None
        assert settings.resolved_handoff_draft_max_tokens == 24000
        assert settings.resolved_handoff_draft_max_tokens == (
            settings.context_window_tokens - settings.llm.max_output_tokens
        )

    def test_draft_budget_stays_wider_than_a_lowered_chat_budget(self) -> None:
        settings = self.make_settings({"CONTEXT_MAX_TOKENS": "8000"})
        assert settings.context_max_tokens == 8000
        assert settings.resolved_handoff_draft_max_tokens == 24000

    def test_draft_budget_is_configurable(self) -> None:
        settings = self.make_settings({"HANDOFF_DRAFT_MAX_TOKENS": "12000"})
        assert settings.handoff_draft_max_tokens == 12000
        assert settings.resolved_handoff_draft_max_tokens == 12000

    @pytest.mark.parametrize(
        ("environ", "expected"),
        [
            ({"HANDOFF_DRAFT_MAX_TOKENS": "30000"}, "HANDOFF_DRAFT_MAX_TOKENS"),
            ({"HANDOFF_DRAFT_MAX_TOKENS": "0"}, "HANDOFF_DRAFT_MAX_TOKENS"),
            ({"HANDOFF_DRAFT_MAX_TOKENS": "-1"}, "HANDOFF_DRAFT_MAX_TOKENS"),
            ({"HANDOFF_DRAFT_MAX_TOKENS": "many"}, "HANDOFF_DRAFT_MAX_TOKENS"),
        ],
    )
    def test_invalid_draft_budget_fails_fast(
        self, environ: dict[str, str], expected: str
    ) -> None:
        with pytest.raises(ContextBudgetConfigError) as raised:
            self.make_settings(environ)
        assert expected in str(raised.value)

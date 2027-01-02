from __future__ import annotations

import pytest
from knowledge.config import RetrievalSettings
from psycopg.conninfo import conninfo_to_dict
from runtime.app.compaction.model import CompactionConfig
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

class TestRemovedHandoffConfiguration:
    def test_settings_no_longer_define_handoff_configuration(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "injected-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                "HANDOFF_CONSUMER_ENABLED": "true",
                "HANDOFF_DRAFT_MAX_TOKENS": "12000",
            }
        )
        for name in (
            "handoff_consumer_enabled",
            "handoff_consumer_group",
            "handoff_claim_idle_ms",
            "handoff_draft_max_tokens",
            "resolved_handoff_draft_max_tokens",
        ):
            assert not hasattr(settings, name)


class TestCompactionConfig:
    def make_settings(self, environ: dict[str, str]) -> Settings:
        return Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "injected-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                **environ,
            }
        )

    def test_compaction_defaults_are_holdout_supported_values(self) -> None:
        settings = self.make_settings({})
        assert settings.compact_trigger_fraction == 0.70
        assert settings.compact_tail_fraction == 0.20
        assert settings.compact_sync_p95_target_ms == 500
        assert settings.compact_failure_threshold == 3

    def test_compaction_config_parses_from_env(self) -> None:
        settings = self.make_settings(
            {
                "COMPACT_TRIGGER_FRACTION": "0.8",
                "COMPACT_TAIL_FRACTION": "0.15",
                "COMPACT_SYNC_P95_TARGET_MS": "400",
                "COMPACT_FAILURE_THRESHOLD": "5",
            }
        )
        assert settings.compact_trigger_fraction == 0.8
        assert settings.compact_tail_fraction == 0.15
        assert settings.compact_sync_p95_target_ms == 400
        assert settings.compact_failure_threshold == 5

    @pytest.mark.parametrize(
        ("environ", "expected"),
        [
            ({"COMPACT_TRIGGER_FRACTION": "0"}, "COMPACT_TRIGGER_FRACTION"),
            ({"COMPACT_TRIGGER_FRACTION": "-0.1"}, "COMPACT_TRIGGER_FRACTION"),
            ({"COMPACT_TRIGGER_FRACTION": "1.2"}, "COMPACT_TRIGGER_FRACTION"),
            ({"COMPACT_TRIGGER_FRACTION": "nan"}, "COMPACT_TRIGGER_FRACTION"),
            ({"COMPACT_TRIGGER_FRACTION": "inf"}, "COMPACT_TRIGGER_FRACTION"),
            ({"COMPACT_TRIGGER_FRACTION": "abc"}, "COMPACT_TRIGGER_FRACTION"),
            ({"COMPACT_TAIL_FRACTION": "0"}, "COMPACT_TAIL_FRACTION"),
            ({"COMPACT_TAIL_FRACTION": "-0.2"}, "COMPACT_TAIL_FRACTION"),
            ({"COMPACT_TAIL_FRACTION": "1"}, "COMPACT_TAIL_FRACTION"),
            ({"COMPACT_TAIL_FRACTION": "0.70"}, "COMPACT_TAIL_FRACTION"),
            ({"COMPACT_TAIL_FRACTION": "0.9"}, "COMPACT_TAIL_FRACTION"),
            ({"COMPACT_TAIL_FRACTION": "nan"}, "COMPACT_TAIL_FRACTION"),
            ({"COMPACT_TAIL_FRACTION": "xyz"}, "COMPACT_TAIL_FRACTION"),
            ({"COMPACT_SYNC_P95_TARGET_MS": "0"}, "COMPACT_SYNC_P95_TARGET_MS"),
            ({"COMPACT_SYNC_P95_TARGET_MS": "-10"}, "COMPACT_SYNC_P95_TARGET_MS"),
            ({"COMPACT_SYNC_P95_TARGET_MS": "slow"}, "COMPACT_SYNC_P95_TARGET_MS"),
            ({"COMPACT_FAILURE_THRESHOLD": "0"}, "COMPACT_FAILURE_THRESHOLD"),
            ({"COMPACT_FAILURE_THRESHOLD": "-1"}, "COMPACT_FAILURE_THRESHOLD"),
            ({"COMPACT_FAILURE_THRESHOLD": "three"}, "COMPACT_FAILURE_THRESHOLD"),
        ],
    )
    def test_invalid_compaction_config_fails_fast(
        self, environ: dict[str, str], expected: str
    ) -> None:
        with pytest.raises(ContextBudgetConfigError) as raised:
            self.make_settings(environ)
        assert expected in str(raised.value)

    def test_direct_compaction_config_rejects_non_finite_and_bool_values(self) -> None:
        with pytest.raises(ContextBudgetConfigError):
            CompactionConfig(trigger_fraction=float("nan"), tail_fraction=0.2)
        with pytest.raises(ContextBudgetConfigError):
            CompactionConfig(trigger_fraction=True, tail_fraction=0.2)  # type: ignore[arg-type]
        with pytest.raises(ContextBudgetConfigError):
            CompactionConfig(trigger_fraction=0.7, tail_fraction=0.2, sync_p95_target_ms=0)


class TestMemoryL0Budget:
    def make_settings(self, environ: dict[str, str]) -> Settings:
        return Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "injected-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                **environ,
            }
        )

    def test_default_l0_budget_is_2000_tokens(self) -> None:
        settings = self.make_settings({})
        assert settings.memory_l0_max_tokens == 2000

    def test_l0_budget_parses_from_env(self) -> None:
        settings = self.make_settings({"MEMORY_L0_MAX_TOKENS": "1500"})
        assert settings.memory_l0_max_tokens == 1500

    @pytest.mark.parametrize(
        ("environ", "expected"),
        [
            ({"MEMORY_L0_MAX_TOKENS": "0"}, "MEMORY_L0_MAX_TOKENS"),
            ({"MEMORY_L0_MAX_TOKENS": "-1"}, "MEMORY_L0_MAX_TOKENS"),
            ({"MEMORY_L0_MAX_TOKENS": "many"}, "MEMORY_L0_MAX_TOKENS"),
        ],
    )
    def test_invalid_l0_budget_fails_fast(
        self, environ: dict[str, str], expected: str
    ) -> None:
        with pytest.raises(ValueError) as raised:
            self.make_settings(environ)
        assert expected in str(raised.value)

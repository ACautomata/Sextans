from __future__ import annotations

from psycopg.conninfo import conninfo_to_dict
from runtime_app.config import Settings
from sextans_llm_provider import ModelPurpose


def make_settings(database_url: str) -> Settings:
    return Settings.from_env(
        {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
            "DATABASE_URL": database_url,
        }
    )


def test_conninfo_preserves_special_characters_in_credentials() -> None:
    settings = make_settings(
        "postgresql://user%20name:p%27a%40ss%3Bword@db.internal:5433/sextans"
    )
    params = conninfo_to_dict(settings.conninfo("runtime_checkpoint"))
    assert params["host"] == "db.internal"
    assert params["port"] == "5433"
    assert params["dbname"] == "sextans"
    assert params["user"] == "user name"
    assert params["password"] == "p'a@ss;word"
    assert params["options"] == "-c search_path=runtime_checkpoint"


def test_conninfo_defaults_port_and_scopes_search_path() -> None:
    settings = make_settings("postgresql://agent_runtime:pw@localhost/sextans")
    params = conninfo_to_dict(settings.conninfo("runtime_checkpoint"))
    assert params["port"] == "5432"
    assert params["user"] == "agent_runtime"
    assert params["password"] == "pw"
    assert params["options"] == "-c search_path=runtime_checkpoint"


def test_single_llm_request_timeout_and_run_timeout_parse_independently() -> None:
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


def test_default_run_timeout_is_independent_from_default_llm_request_timeout() -> None:
    settings = make_settings("postgresql://agent_runtime:pw@localhost/sextans")
    assert settings.llm.endpoint(ModelPurpose.AGENT_MAIN).timeout_seconds == 60.0
    assert settings.run_timeout_seconds == 300.0


def test_default_knowledge_mcp_timeout_covers_agentic_fallback_budget() -> None:
    settings = make_settings("postgresql://agent_runtime:pw@localhost/sextans")
    assert settings.mcp_knowledge_timeout_seconds > 30.0

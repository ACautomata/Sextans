from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_PATH = ROOT / "docker-compose.yml"

OIDC_ENV = {
    "OIDC_ISSUER": "${OIDC_ISSUER:-}",
    "OIDC_CLIENT_ID": "${OIDC_CLIENT_ID:-}",
    "OIDC_CLIENT_SECRET": "${OIDC_CLIENT_SECRET:-}",
    "OIDC_REDIRECT_URI": "${OIDC_REDIRECT_URI:-}",
    "OIDC_SCOPES": "${OIDC_SCOPES:-openid profile email}",
    "OIDC_PROVIDER_NAME": "${OIDC_PROVIDER_NAME:-oidc}",
    "OIDC_POST_LOGIN_REDIRECT": "${OIDC_POST_LOGIN_REDIRECT:-/}",
    "OIDC_HTTP_TIMEOUT": "${OIDC_HTTP_TIMEOUT:-5}",
}

ROLE_DEFAULTS = {
    "CONTROL_PLANE": "control_plane",
    "AGENT_RUNTIME": "agent_runtime",
    "MCP_COMPOUND": "mcp_compound",
    "MCP_PROPERTIES": "mcp_properties",
    "MCP_KNOWLEDGE": "mcp_knowledge",
    "MCP_FORMULATION": "mcp_formulation",
    "MCP_TEMPLATES": "mcp_templates",
    "MCP_MEMORY": "mcp_memory",
}

DATABASE_URL_SERVICES = {
    "agent-runtime": "AGENT_RUNTIME",
    "compound-library": "MCP_COMPOUND",
    "molecule-properties": "MCP_PROPERTIES",
    "formulation-rules": "MCP_FORMULATION",
    "experiment-templates": "MCP_TEMPLATES",
    "memory": "MCP_MEMORY",
    "knowledge": "MCP_KNOWLEDGE",
    "knowledge-ingest": "MCP_KNOWLEDGE",
}

CONTROL_PLANE_SERVICES = (
    "control-plane",
    "control-plane-celery-worker",
    "control-plane-celery-beat",
    "control-plane-consumer",
    "control-plane-outbox-relay",
)


class TestComposeConfigConsistency:
    def test_control_plane_shares_the_runtime_timeout_and_lease_defaults(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        assert "SESSION_RUN_LEASE_SECONDS=600" in example
        assert "RUN_TIMEOUT_SECONDS=300" in example
        timeout = services["agent-runtime"]["environment"]["RUN_TIMEOUT_SECONDS"]
        for name in CONTROL_PLANE_SERVICES:
            env = services[name]["environment"]
            assert env["RUN_TIMEOUT_SECONDS"] == timeout, name
            assert env["SESSION_RUN_LEASE_SECONDS"] == "${SESSION_RUN_LEASE_SECONDS:-600}", name

    def test_control_plane_receives_oidc_settings_from_env(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        env = services["control-plane"]["environment"]
        for key, expected in OIDC_ENV.items():
            assert env.get(key) == expected, f"control-plane {key}"

    def test_control_plane_oidc_settings_file_matches_compose_passthrough(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        env = services["control-plane"]["environment"]
        settings = (ROOT / "services/control-plane/config/settings.py").read_text(encoding="utf-8")
        setting_vars = set(re.findall(r'os\.environ\.get\("(OIDC_[A-Z0-9_]+)"', settings))
        assert setting_vars
        missing = setting_vars - set(env)
        assert missing == set(), f"control-plane compose missing OIDC vars: {sorted(missing)}"

    def test_minio_credentials_are_shared_across_compose_services(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        access = "${MINIO_ACCESS_KEY:-minioadmin}"
        secret = "${MINIO_SECRET_KEY:-minioadmin}"

        minio_env = services["minio"]["environment"]
        assert minio_env["MINIO_ROOT_USER"] == access
        assert minio_env["MINIO_ROOT_PASSWORD"] == secret

        for name in ("control-plane", "knowledge", "knowledge-ingest"):
            env = services[name]["environment"]
            assert env["MINIO_ACCESS_KEY"] == access, f"{name} MINIO_ACCESS_KEY"
            assert env["MINIO_SECRET_KEY"] == secret, f"{name} MINIO_SECRET_KEY"

        for name in ("minio-init", "minio-mirror", "minio-restore"):
            service = services[name]
            env = service["environment"]
            assert env["MINIO_ACCESS_KEY"] == access, f"{name} MINIO_ACCESS_KEY"
            assert env["MINIO_SECRET_KEY"] == secret, f"{name} MINIO_SECRET_KEY"
            entrypoint = service["entrypoint"]
            text = " ".join(entrypoint) if isinstance(entrypoint, list) else str(entrypoint)
            assert "$$MINIO_ACCESS_KEY" in text, f"{name} entrypoint access key"
            assert "$$MINIO_SECRET_KEY" in text, f"{name} entrypoint secret key"
            assert "minioadmin" not in text, f"{name} entrypoint hardcodes minioadmin"

    def test_minio_endpoint_and_bucket_settings_are_shared_across_compose_services(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        for name in ("knowledge", "knowledge-ingest"):
            env = services[name]["environment"]
            assert env["MINIO_ENDPOINT"] == "${MINIO_ENDPOINT:-minio:9000}", f"{name} endpoint"
            assert env["MINIO_CORPUS_BUCKET"] == "${MINIO_CORPUS_BUCKET:-corpus}", f"{name} bucket"
            assert env["MINIO_SECURE"] == "${MINIO_SECURE:-false}", f"{name} secure"
        control_plane = services["control-plane"]["environment"]
        assert control_plane["MINIO_ENDPOINT"] == "${MINIO_ENDPOINT:-minio:9000}"
        assert control_plane["MINIO_ARTIFACTS_BUCKET"] == "${MINIO_ARTIFACTS_BUCKET:-artifacts}"
        assert control_plane["MINIO_SECURE"] == "${MINIO_SECURE:-false}"

    def test_postgres_credentials_are_parameterized_across_compose(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        postgres_env = services["postgres"]["environment"]
        assert postgres_env["POSTGRES_USER"] == "${POSTGRES_USER:-postgres}"
        assert postgres_env["POSTGRES_PASSWORD"] == "${POSTGRES_PASSWORD:-postgres}"
        assert postgres_env["PGBACKREST_PG1_USER"] == "${POSTGRES_USER:-postgres}"

        healthcheck = " ".join(str(part) for part in services["postgres"]["healthcheck"]["test"])
        assert "$POSTGRES_USER" in healthcheck
        assert "$POSTGRES_DB" in healthcheck

        for prefix, default in ROLE_DEFAULTS.items():
            user_var = f"${{{prefix}_DB_USER:-{default}}}"
            password_var = f"${{{prefix}_DB_PASSWORD:-{default}}}"
            assert postgres_env[f"{prefix}_DB_USER"] == user_var
            assert postgres_env[f"{prefix}_DB_PASSWORD"] == password_var

        for name in CONTROL_PLANE_SERVICES:
            env = services[name]["environment"]
            assert env["POSTGRES_USER"] == "${CONTROL_PLANE_DB_USER:-control_plane}", name
            assert env["POSTGRES_PASSWORD"] == "${CONTROL_PLANE_DB_PASSWORD:-control_plane}", name

        for name, prefix in DATABASE_URL_SERVICES.items():
            default = ROLE_DEFAULTS[prefix]
            expected_url = (
                f"postgresql://${{{prefix}_DB_USER:-{default}}}"
                f":${{{prefix}_DB_PASSWORD:-{default}}}@postgres:5432/sextans"
            )
            assert services[name]["environment"]["DATABASE_URL"] == expected_url, name

    def test_postgres_init_script_reads_role_credentials_from_env(self) -> None:
        sql = (ROOT / "deploy/compose/initdb/01-schemas.sql").read_text(encoding="utf-8")
        assert re.search(r"PASSWORD\s+'", sql) is None
        assert sql.count("\\getenv") >= len(ROLE_DEFAULTS) * 2
        for prefix, default in ROLE_DEFAULTS.items():
            assert f"{prefix}_DB_USER" in sql, prefix
            assert f"{prefix}_DB_PASSWORD" in sql, prefix
            assert f"CREATE ROLE {default}" not in sql, f"{default} role hardcoded"

    def test_env_example_documents_compose_credentials(self) -> None:
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        assert "POSTGRES_USER=postgres" in env_example
        assert "POSTGRES_PASSWORD=postgres" in env_example
        for prefix, default in ROLE_DEFAULTS.items():
            assert f"{prefix}_DB_USER={default}" in env_example, prefix
            assert f"{prefix}_DB_PASSWORD={default}" in env_example, prefix
        assert "MINIO_ACCESS_KEY=minioadmin" in env_example
        assert "MINIO_SECRET_KEY=minioadmin" in env_example
        for oidc_var in OIDC_ENV:
            assert oidc_var in env_example, oidc_var

    def test_env_example_allows_internal_readiness_hostname_without_wildcard(self) -> None:
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        assert "DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,control-plane" in env_example
        assert "DJANGO_ALLOWED_HOSTS=*" not in env_example

    def test_deploy_readme_documents_credential_configuration(self) -> None:
        readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
        for phrase in (
            "OIDC_ISSUER",
            "MINIO_ACCESS_KEY",
            "MINIO_SECRET_KEY",
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
            "CONTROL_PLANE_DB_PASSWORD",
        ):
            assert phrase in readme, f"deploy/README.md missing: {phrase}"

    def test_context_budget_documentation_matches_compose_and_env_defaults(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        env = services["agent-runtime"]["environment"]
        assert env["CONTEXT_WINDOW_TOKENS"] == "${CONTEXT_WINDOW_TOKENS:-32000}"
        assert env["LLM_MAX_OUTPUT_TOKENS"] == "${LLM_MAX_OUTPUT_TOKENS:-8000}"
        assert env["CONTEXT_MAX_TOKENS"] == "${CONTEXT_MAX_TOKENS:-24000}"
        assert env["TOOL_OUTPUT_MAX_CHARS"] == "${TOOL_OUTPUT_MAX_CHARS:-12000}"
        for name in ("knowledge", "knowledge-ingest"):
            assert (
                services[name]["environment"]["LLM_MAX_OUTPUT_TOKENS"]
                == "${LLM_MAX_OUTPUT_TOKENS:-8000}"
            ), name

        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        for expected in (
            "CONTEXT_WINDOW_TOKENS=32000",
            "LLM_MAX_OUTPUT_TOKENS=8000",
            "CONTEXT_MAX_TOKENS=24000",
            "TOOL_OUTPUT_MAX_CHARS=12000",
            "o200k_base",
            "128k",
        ):
            assert expected in example, expected

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for expected in (
            "CONTEXT_WINDOW_TOKENS",
            "LLM_MAX_OUTPUT_TOKENS",
            "CONTEXT_MAX_TOKENS",
            "CONTEXT_MAX_TOKENS + LLM_MAX_OUTPUT_TOKENS <= CONTEXT_WINDOW_TOKENS",
            "o200k_base",
            "128k",
            "32000 / 8000 / 24000",
        ):
            assert expected in readme, expected

        provider_readme = (ROOT / "packages/llm-provider/README.md").read_text(encoding="utf-8")
        assert "LLM_MAX_OUTPUT_TOKENS" in provider_readme
        assert "max_tokens" in provider_readme

from __future__ import annotations

import ast
import copy
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_PATH = ROOT / "docker-compose.yml"
SETTINGS_PATH = ROOT / "services/control-plane/config/settings.py"
ENV_EXAMPLE_PATH = ROOT / ".env.example"
ENV_VAR_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")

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
    "MCP_NUMERICS": "mcp_numerics",
    "MCP_PLANNING": "mcp_planning",
}

MCP_DATABASES = {
    "MCP_COMPOUND": "sextans_mcp_compound",
    "MCP_PROPERTIES": "sextans_mcp_properties",
    "MCP_KNOWLEDGE": "sextans_mcp_knowledge",
    "MCP_FORMULATION": "sextans_mcp_formulation",
    "MCP_TEMPLATES": "sextans_mcp_templates",
    "MCP_NUMERICS": "sextans_mcp_numerics",
    "MCP_PLANNING": "sextans_mcp_planning",
}

DATABASE_URL_SERVICES = {
    "agent-runtime": "AGENT_RUNTIME",
    "compound-library": "MCP_COMPOUND",
    "molecule-properties": "MCP_PROPERTIES",
    "formulation-rules": "MCP_FORMULATION",
    "experiment-templates": "MCP_TEMPLATES",
    "numerics": "MCP_NUMERICS",
    "planning": "MCP_PLANNING",
    "knowledge": "MCP_KNOWLEDGE",
    "knowledge-ingest": "MCP_KNOWLEDGE",
}

CONTROL_PLANE_SERVICES = (
    "control-plane",
    "control-plane-celery-worker",
    "control-plane-celery-beat",
    "control-plane-consumer",
)


@dataclass(frozen=True)
class SettingsTransportException:
    """A settings env var intentionally not injected into the control-plane web service."""

    reason: str
    injected_by: str | None = None


# Every exception must be explicit, explained, and verified by
# test_settings_transport_exceptions_are_explicit_and_current. Keys are exact
# variable names; wildcard or pattern ignores are not allowed.
SETTINGS_TRANSPORT_EXCEPTIONS: dict[str, SettingsTransportException] = {
    "POSTGRES_TEST_DB": SettingsTransportException(
        "pytest-only test database name; production containers never run tests"
    ),
    "CELERY_TASK_ALWAYS_EAGER": SettingsTransportException(
        "test/development flag; containers always use the real Redis broker"
    ),
    "RATE_LIMIT_KEY_PREFIX": SettingsTransportException(
        "internal Redis key namespace; the compose default 'ratelimit' is intentional"
    ),
    "EVENT_CONSUMER_GROUP": SettingsTransportException(
        "internal consumer group identity; the consumer uses the 'control-plane' default"
    ),
    "DB_CONN_MAX_AGE": SettingsTransportException(
        "web keeps the 60s settings default; background control-plane services pin "
        "DB_CONN_MAX_AGE=0 for their own process lifetime"
    ),
    "CELERY_RESULT_BACKEND": SettingsTransportException(
        "only Celery worker/beat read the result backend; control-plane falls back to REDIS_URL",
        injected_by="control-plane-celery-worker",
    ),
    "EVENT_CLAIM_IDLE_MS": SettingsTransportException(
        "consumer-only setting; the control-plane web process never claims events",
        injected_by="control-plane-consumer",
    ),
    "EVENT_MAX_DELIVERIES": SettingsTransportException(
        "consumer-only dead-letter policy; injected by control-plane-consumer",
        injected_by="control-plane-consumer",
    ),
    "EVENT_DEAD_LETTER_STREAM": SettingsTransportException(
        "consumer-only dead-letter stream name; injected by control-plane-consumer",
        injected_by="control-plane-consumer",
    ),
}


class ControlPlaneEnvironmentReconciler:
    """Reconciles settings env reads, compose injection and .env.example documentation."""

    def __init__(self, services: Mapping[str, dict]) -> None:
        self._services = services

    def environment(self, service: str) -> dict[str, str]:
        environment = self._services[service]["environment"]
        assert isinstance(environment, dict), service
        return environment

    @classmethod
    def load_settings_env_vars(cls, path: Path = SETTINGS_PATH) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "get" and ast.unparse(node.func.value) in {
                    "environ",
                    "os.environ",
                }:
                    for argument in node.args[:1]:
                        if cls._is_env_var_name(argument):
                            names.add(argument.value)
                if node.func.attr == "from_env":
                    for argument in node.args:
                        if cls._is_env_var_name(argument):
                            names.add(argument.value)
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "ENV_VAR"
                        and cls._is_env_var_name(node.value)
                    ):
                        names.add(node.value.value)
        return names

    @staticmethod
    def _is_env_var_name(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and bool(ENV_VAR_NAME.match(node.value))
        )

    def interpolated_vars(self, service_names: Sequence[str]) -> set[str]:
        variables: set[str] = set()
        for name in service_names:
            for value in self.environment(name).values():
                variables.update(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", str(value)))
        return variables

    @staticmethod
    def documented_env_example_vars(path: Path = ENV_EXAMPLE_PATH) -> set[str]:
        return set(
            re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]*)=", path.read_text(encoding="utf-8"), re.M)
        )

    def missing_settings_transport(
        self, exceptions: Mapping[str, SettingsTransportException]
    ) -> set[str]:
        required = self.load_settings_env_vars() - set(exceptions)
        return required - set(self.environment("control-plane"))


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
            database = MCP_DATABASES.get(prefix, "sextans")
            expected_url = (
                f"postgresql://${{{prefix}_DB_USER:-{default}}}"
                f":${{{prefix}_DB_PASSWORD:-{default}}}@postgres:5432/{database}"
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

    def test_postgres_init_mount_excludes_post_migration_grants(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        volumes = services["postgres"]["volumes"]
        assert any(
            volume.startswith(
                "./deploy/compose/initdb/01-schemas.sql:/docker-entrypoint-initdb.d/"
            )
            for volume in volumes
        )
        assert any(
            volume.startswith(
                "./deploy/compose/initdb/03-existing-database-provisioning.sql:"
                "/docker-entrypoint-initdb.d/"
            )
            for volume in volumes
        )
        assert any(
            volume.startswith(
                "./deploy/compose/initdb/04-mcp-databases.sql:"
                "/docker-entrypoint-initdb.d/"
            )
            for volume in volumes
        )
        assert not any("02-runtime-least-privilege.sql" in volume for volume in volumes)
        initialization = (ROOT / "deploy/compose/initdb/01-schemas.sql").read_text(
            encoding="utf-8"
        )
        assert "GRANT SELECT ON identity.user" not in initialization
        delivery = (
            ROOT / "deploy/compose/initdb/02-runtime-least-privilege.sql"
        ).read_text(encoding="utf-8")
        assert (
            "GRANT SELECT, INSERT ON session.raw_archive_search_entry TO agent_runtime"
            in delivery
        )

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
        assert env["TOOL_RESULT_CHECKPOINT_MAX_CHARS"] == (
            "${TOOL_RESULT_CHECKPOINT_MAX_CHARS:-64000}"
        )
        assert env["TOOL_RESULT_SESSION_MAX_CHARS"] == (
            "${TOOL_RESULT_SESSION_MAX_CHARS:-256000}"
        )
        assert env["MEMORY_L0_MAX_TOKENS"] == "${MEMORY_L0_MAX_TOKENS:-2000}"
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
            "TOOL_RESULT_CHECKPOINT_MAX_CHARS=64000",
            "TOOL_RESULT_SESSION_MAX_CHARS=256000",
            "MEMORY_L0_MAX_TOKENS=2000",
            "checkpoint_result_limit",
            "checkpoint_session_limit",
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
            "TOOL_RESULT_CHECKPOINT_MAX_CHARS",
            "TOOL_RESULT_SESSION_MAX_CHARS",
            "checkpoint_result_limit",
            "checkpoint_session_limit",
            "ADR-0015",
            "o200k_base",
            "128k",
            "32000 / 8000 / 24000",
        ):
            assert expected in readme, expected

        adr = ROOT / "docs/adr/0015-tool-result-checkpoint-retention.md"
        assert adr.exists()
        adr_text = adr.read_text(encoding="utf-8")
        for expected in (
            "64000",
            "256000",
            "checkpoint_result_limit",
            "checkpoint_session_limit",
            "raw_record_id",
            "TOOL_CALL_COMPLETED",
        ):
            assert expected in adr_text, expected

        deploy_readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
        assert "MEMORY_L0_MAX_TOKENS" in deploy_readme

        provider_readme = (ROOT / "packages/llm-provider/README.md").read_text(encoding="utf-8")
        assert "LLM_MAX_OUTPUT_TOKENS" in provider_readme
        assert "max_tokens" in provider_readme
    def test_mcp_call_budget_documentation_matches_compose_and_env_defaults(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        env = services["agent-runtime"]["environment"]
        assert env["MCP_CALL_BUDGET_SECONDS"] == "${MCP_CALL_BUDGET_SECONDS:-40}"
        assert env["MCP_KNOWLEDGE_TIMEOUT_SECONDS"] == "${MCP_KNOWLEDGE_TIMEOUT_SECONDS:-35}"
        assert env["MCP_MAX_RETRIES"] == "${MCP_MAX_RETRIES:-2}"

        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        assert "MCP_CALL_BUDGET_SECONDS=40" in example
        assert "MCP_KNOWLEDGE_TIMEOUT_SECONDS=35" in example

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for expected in (
            "MCP_CALL_BUDGET_SECONDS",
            "40s",
            "41s",
            "17.5s",
            "30.6s",
            "RUN_TIMEOUT_SECONDS",
        ):
            assert expected in readme, expected

    def test_every_control_plane_settings_env_var_is_injected_by_compose(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        reconciler = ControlPlaneEnvironmentReconciler(services)
        missing = reconciler.missing_settings_transport(SETTINGS_TRANSPORT_EXCEPTIONS)
        assert missing == set(), (
            f"control-plane compose missing settings env vars: {sorted(missing)}"
        )

    def test_removing_any_required_control_plane_passthrough_fails_reconciliation(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        reconciler = ControlPlaneEnvironmentReconciler(services)
        required = reconciler.load_settings_env_vars() - set(SETTINGS_TRANSPORT_EXCEPTIONS)
        assert required
        for variable in sorted(required):
            mutated = copy.deepcopy(services)
            mutated["control-plane"]["environment"].pop(variable)
            missing = ControlPlaneEnvironmentReconciler(mutated).missing_settings_transport(
                SETTINGS_TRANSPORT_EXCEPTIONS
            )
            assert variable in missing, f"removing {variable} from compose must fail the check"

    def test_settings_transport_exceptions_are_explicit_and_current(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        reconciler = ControlPlaneEnvironmentReconciler(services)
        settings_vars = reconciler.load_settings_env_vars()
        control_plane_env = reconciler.environment("control-plane")
        for variable, exception in SETTINGS_TRANSPORT_EXCEPTIONS.items():
            assert ENV_VAR_NAME.match(variable) and "*" not in variable, variable
            assert exception.reason.strip(), f"{variable} exception needs a reason"
            assert variable in settings_vars, f"stale exception not read by settings: {variable}"
            assert variable not in control_plane_env, (
                f"{variable} is injected into control-plane; remove the stale exception"
            )
            if exception.injected_by is not None:
                assert exception.injected_by in CONTROL_PLANE_SERVICES, variable
                injected = reconciler.environment(exception.injected_by)
                assert variable in injected, f"{variable} missing from {exception.injected_by}"

    def test_control_plane_compose_interpolations_are_documented_in_env_example(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        reconciler = ControlPlaneEnvironmentReconciler(services)
        missing = reconciler.interpolated_vars(CONTROL_PLANE_SERVICES) - (
            reconciler.documented_env_example_vars()
        )
        assert missing == set(), f".env.example missing compose variables: {sorted(missing)}"

    def test_removing_any_env_example_line_fails_documentation_reconciliation(
        self, tmp_path: Path
    ) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        reconciler = ControlPlaneEnvironmentReconciler(services)
        references = reconciler.interpolated_vars(CONTROL_PLANE_SERVICES)
        original = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        for variable in sorted(references):
            pattern = re.compile(rf"^\s*#?\s*{re.escape(variable)}=")
            stripped = "\n".join(
                line for line in original.splitlines() if not pattern.match(line)
            )
            candidate = tmp_path / f"missing-{variable}.env"
            candidate.write_text(stripped, encoding="utf-8")
            missing = reconciler.interpolated_vars(CONTROL_PLANE_SERVICES) - (
                reconciler.documented_env_example_vars(candidate)
            )
            assert variable in missing, f"removing {variable} from .env.example must fail"

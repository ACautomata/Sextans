from __future__ import annotations

import re
from pathlib import Path

import yaml
from offline.healthcheck import DEFAULT_SERVICES

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_PATH = ROOT / "docker-compose.yml"
UPGRADE_SCRIPT = ROOT / "deploy/upgrade/upgrade.sh"
ROLLBACK_SCRIPT = ROOT / "deploy/upgrade/rollback.sh"
RESTORE_SCRIPT = ROOT / "deploy/backup/restore.sh"

ONE_SHOT_SERVICES = {"minio-permissions", "minio-init", "minio-mirror", "minio-restore"}
INFRASTRUCTURE_SERVICES = {"postgres", "redis", "minio"}


class TestServiceInventory:
    def shell_array(self, script: Path, name: str) -> list[str]:
        text = script.read_text(encoding="utf-8")
        match = re.search(
            rf"^{re.escape(name)}=\(\n(.*?)\n\)", text, re.MULTILINE | re.DOTALL
        )
        assert match is not None, f"{script.name} does not define {name}"
        items: list[str] = []
        for line in match.group(1).splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            items.extend(stripped.split())
        return items

    def compose_services(self) -> dict:
        return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]

    def default_running_services(self) -> set[str]:
        services = self.compose_services()
        return {
            name
            for name, service in services.items()
            if "profiles" not in service and name not in ONE_SHOT_SERVICES
        }

    def application_services(self) -> set[str]:
        return self.default_running_services() - INFRASTRUCTURE_SERVICES

    def test_default_running_services_include_celery_worker_and_scheduler(self) -> None:
        running = self.default_running_services()
        assert "control-plane-celery-worker" in running
        assert "control-plane-celery-beat" in running
        assert running == {
            "postgres",
            "redis",
            "minio",
            "agent-runtime",
            "compound-library",
            "molecule-properties",
            "knowledge",
            "formulation-rules",
            "experiment-templates",
            "numerics",
            "planning",
            "solver-worker",
            "collaboration",
            "knowledge-ingest",
            "control-plane",
            "control-plane-celery-worker",
            "control-plane-celery-beat",
            "control-plane-consumer",
            "web",
            "admin",
            "operations-exporter",
        }

    def test_new_services_are_isolated_and_hardened(self) -> None:
        compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
        services = compose["services"]
        assert compose["networks"]["solver-net"]["internal"] is True
        for name in ("numerics", "planning", "solver-worker"):
            service = services[name]
            assert not service.get("ports"), name
            assert not service.get("privileged"), name
            assert service.get("network_mode") not in {"host"}
            assert service.get("pid") not in {"host"}
            assert service.get("ipc") not in {"host"}
            volumes = service.get("volumes", []) or []
            for volume in volumes:
                text = volume if isinstance(volume, str) else str(volume)
                assert "docker.sock" not in text, (name, text)
            networks = service["networks"]
            names = set(networks) if isinstance(networks, (list, dict)) else {networks}
            if name == "solver-worker":
                assert names == {"solver-net"}
            elif name == "numerics":
                assert {"edge", "solver-net"} <= names

    def test_solver_worker_has_no_business_credentials_or_alembic_entrypoint(self) -> None:
        services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
        worker = services["solver-worker"]
        numerics = services["numerics"]
        assert worker["image"] == numerics["image"]
        assert not worker.get("build")
        assert worker.get("entrypoint") in (None, [])
        command = worker.get("command") or []
        command_text = " ".join(command if isinstance(command, list) else [str(command)])
        assert "alembic" not in command_text
        assert "8016" in command_text
        assert worker["read_only"] is True
        assert str(worker["user"]).split(":")[0] not in {"0", "root"}
        assert "ALL" in worker["cap_drop"]
        assert "no-new-privileges:true" in worker["security_opt"]
        assert "8016/healthz" in " ".join(worker["healthcheck"]["test"])

        forbidden_env = {
            "DATABASE_URL",
            "REDIS_URL",
            "INTERNAL_JWT_SECRET",
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
            "MINIO_ACCESS_KEY",
            "MINIO_SECRET_KEY",
        }
        env = worker["environment"]
        assert forbidden_env.isdisjoint(env), forbidden_env & set(env)
        for key, value in env.items():
            assert not key.endswith(("_PASSWORD", "_API_KEY", "_DB_USER")), key
            assert "postgres://" not in str(value) and "redis://" not in str(value)
            assert "@postgres" not in str(value)

    def test_migration_service_lists_include_new_mcps_and_exclude_worker(self) -> None:
        root = ROOT
        for relative in (
            "deploy/offline/install.sh",
            "deploy/backup/restore.sh",
            "deploy/upgrade/upgrade.sh",
        ):
            text = (root / relative).read_text(encoding="utf-8")
            match = re.search(r"^MCP_MIGRATION_SERVICES=\(([^)]*)\)", text, re.M)
            assert match is not None, relative
            services = match.group(1).split()
            assert {"numerics", "planning"} <= set(services), relative
            assert "solver-worker" not in services, relative

        install_text = (root / "deploy/offline/install.sh").read_text(encoding="utf-8")
        migration_loop = install_text.index('for service in "${MCP_MIGRATION_SERVICES[@]}"')
        least_privilege = install_text.index("02-runtime-least-privilege.sql")
        assert migration_loop < least_privilege
        for relative in (
            "deploy/offline/install.sh",
            "deploy/backup/restore.sh",
            "deploy/upgrade/upgrade.sh",
        ):
            text = (root / relative).read_text(encoding="utf-8")
            assert "04-mcp-databases.sql" in text, relative
            assert text.index("04-mcp-databases.sql") < text.index("alembic upgrade head"), (
                relative
            )

    def test_healthcheck_covers_every_default_running_service(self) -> None:
        assert len(DEFAULT_SERVICES) == len(set(DEFAULT_SERVICES))
        assert set(DEFAULT_SERVICES) == self.default_running_services()

    def test_upgrade_rolling_order_covers_every_application_service(self) -> None:
        services = self.shell_array(UPGRADE_SCRIPT, "ROLLING_ORDER")
        assert len(services) == len(set(services))
        assert set(services) == self.application_services()

    def test_rollback_order_is_reverse_of_upgrade_rolling_order(self) -> None:
        upgrade = self.shell_array(UPGRADE_SCRIPT, "ROLLING_ORDER")
        rollback = self.shell_array(ROLLBACK_SCRIPT, "ROLLBACK_ORDER")
        assert len(rollback) == len(set(rollback))
        assert set(rollback) == self.application_services()
        assert rollback == list(reversed(upgrade))

    def test_restore_stops_every_application_service(self) -> None:
        services = self.shell_array(RESTORE_SCRIPT, "APP_SERVICES")
        assert len(services) == len(set(services))
        assert set(services) == self.application_services()

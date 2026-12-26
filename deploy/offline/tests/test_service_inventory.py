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
            "memory",
            "collaboration",
            "knowledge-ingest",
            "control-plane",
            "control-plane-celery-worker",
            "control-plane-celery-beat",
            "control-plane-consumer",
            "control-plane-outbox-relay",
            "web",
            "operations-exporter",
        }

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

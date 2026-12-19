from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from offline.versioning import Changelog, SemanticVersion, VersionFile

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_PATH = ROOT / "docker-compose.yml"
SCRIPTS = [
    ROOT / "deploy/offline/build_package.sh",
    ROOT / "deploy/offline/install.sh",
    ROOT / "deploy/backup/backup.sh",
    ROOT / "deploy/backup/restore.sh",
    ROOT / "deploy/upgrade/upgrade.sh",
    ROOT / "deploy/upgrade/rollback.sh",
    ROOT / "deploy/upgrade/smoke.sh",
]


def run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def load_compose() -> dict:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def test_nginx_routes_frontend_api_sse_and_health() -> None:
    config = (ROOT / "deploy/compose/nginx/nginx.conf").read_text(encoding="utf-8")
    assert "location /api/" in config
    assert "proxy_pass http://control-plane:8000;" in config
    assert "proxy_buffering off;" in config
    assert "proxy_cache off;" in config
    assert "proxy_read_timeout 3600s;" in config
    assert "proxy_http_version 1.1;" in config
    assert 'proxy_set_header Connection "";' in config
    assert "location = /healthz" in config
    assert "location = /readyz" in config
    assert "try_files $uri /index.html;" in config
    assert "log_format json_escape escape=json" in config


def test_nginx_overwrites_client_supplied_forwarded_for() -> None:
    config = (ROOT / "deploy/compose/nginx/nginx.conf").read_text(encoding="utf-8")
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in config
    assert "proxy_add_x_forwarded_for" not in config
    assert "proxy_set_header X-Real-IP $remote_addr;" in config


def test_compose_control_plane_trusts_only_the_pinned_proxy_network() -> None:
    compose = load_compose()
    assert compose["networks"]["default"]["ipam"]["config"][0]["subnet"] == "172.28.0.0/24"
    env = compose["services"]["control-plane"]["environment"]
    assert env["TRUSTED_PROXY_CIDRS"] == "${TRUSTED_PROXY_CIDRS:-172.28.0.0/24}"


def test_all_scripts_pass_bash_syntax_check() -> None:
    for script in SCRIPTS:
        result = subprocess.run(
            ["bash", "-n", str(script)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, f"{script}: {result.stderr}"


def test_scripts_are_executable() -> None:
    for script in SCRIPTS:
        assert os.access(script, os.X_OK), f"{script} is not executable"


def test_compose_config_is_valid() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available")
    result = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_PATH), "config", "-q"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_compose_services_use_json_file_logging_with_rotation() -> None:
    compose = load_compose()
    expected = {"driver": "json-file", "options": {"max-size": "50m", "max-file": "5"}}
    for name, service in compose["services"].items():
        assert service.get("logging") == expected, f"{name} logging config"


def test_compose_long_running_services_have_healthchecks() -> None:
    compose = load_compose()
    one_shot = {"minio-permissions", "minio-init", "minio-mirror", "minio-restore"}
    for name, service in compose["services"].items():
        if name in one_shot:
            continue
        assert "healthcheck" in service, f"{name} is missing healthcheck"


def test_compose_infrastructure_starts_before_application_services() -> None:
    compose = load_compose()
    services = compose["services"]
    control_plane_deps = services["control-plane"]["depends_on"]
    assert control_plane_deps["postgres"]["condition"] == "service_healthy"
    assert control_plane_deps["redis"]["condition"] == "service_healthy"
    assert control_plane_deps["minio-init"]["condition"] == "service_completed_successfully"
    assert control_plane_deps["agent-runtime"]["condition"] == "service_healthy"
    runtime_deps = services["agent-runtime"]["depends_on"]
    for dependency in (
        "postgres",
        "redis",
        "compound-library",
        "molecule-properties",
        "knowledge",
        "formulation-rules",
        "experiment-templates",
    ):
        assert runtime_deps[dependency]["condition"] == "service_healthy"
    assert services["knowledge-ingest"]["depends_on"]["knowledge"]["condition"] == "service_healthy"
    assert services["web"]["depends_on"]["control-plane"]["condition"] == "service_healthy"
    for worker in ("control-plane-consumer", "control-plane-outbox-relay"):
        assert services[worker]["depends_on"]["control-plane"]["condition"] == "service_healthy"
        assert services[worker]["depends_on"]["redis"]["condition"] == "service_healthy"


def test_compose_workers_expose_health_ports() -> None:
    compose = load_compose()
    services = compose["services"]
    assert services["knowledge-ingest"]["environment"]["WORKER_PORT"] == "8010"
    assert "8010/healthz" in " ".join(services["knowledge-ingest"]["healthcheck"]["test"])
    assert services["control-plane-outbox-relay"]["environment"]["RELAY_PORT"] == "8011"
    assert "8011/healthz" in " ".join(
        services["control-plane-outbox-relay"]["healthcheck"]["test"]
    )
    assert services["control-plane-consumer"]["environment"]["CONSUMER_PORT"] == "8012"
    assert "8012/healthz" in " ".join(
        services["control-plane-consumer"]["healthcheck"]["test"]
    )


def test_compose_postgres_enables_pgbackrest_wal_archiving() -> None:
    compose = load_compose()
    postgres = compose["services"]["postgres"]
    command = " ".join(str(part) for part in postgres["command"])
    assert "archive_mode=on" in command
    assert "pgbackrest --stanza=sextans archive-push %p" in command
    volumes = " ".join(str(volume) for volume in postgres["volumes"])
    assert "pgbackrest.conf:/etc/pgbackrest/pgbackrest.conf:ro" in volumes
    assert "pgbackrest-repo:/var/lib/pgbackrest" in volumes
    assert postgres["build"]["dockerfile"] == "deploy/postgres/Dockerfile"


def test_compose_monitoring_and_backup_profiles() -> None:
    compose = load_compose()
    services = compose["services"]
    assert services["prometheus"]["profiles"] == ["monitoring"]
    assert services["grafana"]["profiles"] == ["monitoring"]
    assert services["prometheus"]["depends_on"]["control-plane"]["condition"] == "service_healthy"
    assert services["grafana"]["depends_on"]["prometheus"]["condition"] == "service_healthy"
    assert services["minio-mirror"]["profiles"] == ["backup"]
    assert services["minio-restore"]["profiles"] == ["backup"]


def test_compose_services_carry_service_name_and_version() -> None:
    compose = load_compose()
    services = compose["services"]
    for name in (
        "control-plane",
        "control-plane-consumer",
        "control-plane-outbox-relay",
        "agent-runtime",
        "compound-library",
        "molecule-properties",
        "knowledge",
        "formulation-rules",
        "experiment-templates",
        "knowledge-ingest",
    ):
        env = services[name]["environment"]
        assert env["SERVICE_NAME"] == name
        assert "SEXTANS_VERSION" in env


def test_build_package_dry_run_prints_packaging_steps(tmp_path) -> None:
    result = run_script(
        ROOT / "deploy/offline/build_package.sh",
        "--dry-run",
        "--version",
        "0.1.0",
        "--output",
        str(tmp_path / "dist"),
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "docker compose" in output and "build" in output
    assert "docker save -o" in output
    assert "manifest.py generate" in output
    assert "tar -czf" in output
    assert "sha256sum" in output
    assert not (tmp_path / "dist").exists()


def test_install_dry_run_prints_load_compose_and_health_steps(tmp_path) -> None:
    package = tmp_path / "sextans-offline-0.1.0"
    package.mkdir()
    result = run_script(
        ROOT / "deploy/offline/install.sh", "--dry-run", "--package", str(package)
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "sha256sum -c SHA256SUMS" in output
    assert "manifest.py verify" in output
    assert "docker load -i" in output
    assert "docker compose up -d --no-build" in output
    assert "healthcheck.py" in output


def test_backup_dry_run_prints_pgbackrest_and_minio_mirror() -> None:
    result = run_script(ROOT / "deploy/backup/backup.sh", "--dry-run", "--type", "full")
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "pgbackrest --stanza=sextans" in output
    assert "--type=full" in output
    assert "minio-mirror" in output


def test_restore_dry_run_prints_pitr_restore_and_minio_restore() -> None:
    result = run_script(
        ROOT / "deploy/backup/restore.sh",
        "--dry-run",
        "--target-time",
        "2026-12-19 08:30:00+00",
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "stop postgres" in output
    assert "--type=time" in output
    assert "--target=2026-12-19 08:30:00+00" in output
    assert "minio-restore" in output
    assert "healthcheck.py" in output


def test_upgrade_dry_run_prints_ordered_migrations_and_restarts(tmp_path) -> None:
    package = tmp_path / "sextans-offline-0.2.0"
    package.mkdir()
    (package / "VERSION").write_text("0.2.0\n", encoding="utf-8")
    (package / "CHANGELOG.md").write_text("## [0.2.0] - 2026-12-19\n", encoding="utf-8")
    result = run_script(
        ROOT / "deploy/upgrade/upgrade.sh", "--dry-run", "--package", str(package)
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "versioning.py compare" in output
    assert "versioning.py check-changelog" in output
    assert "manifest.py verify" in output
    assert "backup.sh --type full" in output
    assert "docker load -i" in output
    assert "manage.py migrate --database=default" in output
    assert "alembic upgrade head" in output
    assert "up -d --no-build --no-deps" in output
    assert "healthcheck.py" in output
    assert "smoke.sh" in output
    # Migrations run before services are restarted.
    assert output.index("manage.py migrate") < output.index("up -d --no-build --no-deps")
    # MCP servers restart before control-plane.
    assert output.index("up -d --no-build --no-deps compound-library") < output.index(
        "up -d --no-build --no-deps control-plane"
    )


def test_rollback_dry_run_prints_image_load_and_reverse_restart(tmp_path) -> None:
    package = tmp_path / "sextans-offline-0.1.0"
    package.mkdir()
    (package / "VERSION").write_text("0.1.0\n", encoding="utf-8")
    result = run_script(
        ROOT / "deploy/upgrade/rollback.sh", "--dry-run", "--package", str(package)
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "manifest.py verify" in output
    assert "docker load -i" in output
    assert "up -d --no-build --no-deps" in output
    assert "healthcheck.py" in output
    assert "smoke.sh" in output
    assert output.index("up -d --no-build --no-deps web") < output.index(
        "up -d --no-build --no-deps control-plane"
    )


def test_smoke_dry_run_prints_health_and_metrics_checks() -> None:
    result = run_script(ROOT / "deploy/upgrade/smoke.sh", "--dry-run")
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "/healthz" in output
    assert "/readyz" in output
    assert "/metrics" in output


def test_prometheus_scrapes_every_service_with_metrics() -> None:
    config = yaml.safe_load(
        (ROOT / "deploy/monitoring/prometheus.yml").read_text(encoding="utf-8")
    )
    targets = {
        target
        for scrape in config["scrape_configs"]
        for static in scrape["static_configs"]
        for target in static["targets"]
    }
    assert targets == {
        "control-plane:8000",
        "agent-runtime:8001",
        "compound-library:8002",
        "molecule-properties:8003",
        "knowledge:8004",
        "formulation-rules:8005",
        "experiment-templates:8006",
        "knowledge-ingest:8010",
        "control-plane-outbox-relay:8011",
        "control-plane-consumer:8012",
    }
    assert "/etc/prometheus/alerts.yml" in config["rule_files"]


def test_alert_rules_file_is_an_interface_without_builtin_rules() -> None:
    rules = yaml.safe_load(
        (ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8")
    )
    assert isinstance(rules["groups"], list)
    assert rules["groups"][0]["rules"] == []
    text = (ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8")
    for metric in (
        "sextans_http_errors_total",
        "sextans_http_request_duration_seconds_bucket",
        "sextans_sse_connections",
        "sextans_tool_call_duration_seconds_bucket",
        "sextans_llm_tokens_total",
        "sextans_queue_depth",
        "sextans_outbox_backlog",
    ):
        assert metric in text


def test_grafana_dashboard_covers_required_panels() -> None:
    dashboard = json.loads(
        (ROOT / "deploy/monitoring/grafana/dashboards/sextans.json").read_text(
            encoding="utf-8"
        )
    )
    expressions = " ".join(
        target["expr"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    )
    for metric in (
        "sextans_http_requests_total",
        "sextans_http_errors_total",
        "sextans_http_request_duration_seconds_bucket",
        "sextans_sse_connections",
        "sextans_tool_call_duration_seconds_bucket",
        "sextans_llm_tokens_total",
        "sextans_queue_depth",
        "sextans_outbox_backlog",
    ):
        assert metric in expressions
    assert len(dashboard["panels"]) >= 8
    datasource = yaml.safe_load(
        (
            ROOT
            / "deploy/monitoring/grafana/provisioning/datasources/prometheus.yml"
        ).read_text(encoding="utf-8")
    )
    assert datasource["datasources"][0]["url"] == "http://prometheus:9090"
    provider = yaml.safe_load(
        (
            ROOT
            / "deploy/monitoring/grafana/provisioning/dashboards/dashboards.yml"
        ).read_text(encoding="utf-8")
    )
    assert provider["providers"][0]["options"]["path"] == "/var/lib/grafana/dashboards"


def test_version_file_matches_changelog() -> None:
    version = VersionFile(ROOT / "VERSION").read()
    assert version == SemanticVersion.parse("0.1.0")
    assert Changelog(ROOT / "CHANGELOG.md").has_version(version)


def test_restore_drill_and_deploy_docs_exist() -> None:
    deploy_readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
    for phrase in (
        "离线交付包",
        "备份与恢复",
        "升级与回滚",
        "监控",
        "healthz",
        "readyz",
        "/metrics",
    ):
        assert phrase in deploy_readme
    drill = (ROOT / "deploy/backup/restore-drill.md").read_text(encoding="utf-8")
    assert "PITR" in drill
    assert "restore.sh" in drill
    assert "pgbackrest" in drill

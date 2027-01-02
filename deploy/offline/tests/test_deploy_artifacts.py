from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml
from offline.manifest import PackageManifest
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
    ROOT / "deploy/acceptance/run_final_tree_acceptance.sh",
]


class TestDeployArtifacts:
    def run_script(
        self, script: Path, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def load_compose(self) -> dict:
        return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))

    def compose_relative_bind_mount_sources(self) -> list[str]:
        sources: set[str] = set()
        for service in self.load_compose()["services"].values():
            for volume in service.get("volumes", []):
                if isinstance(volume, str) and volume.startswith("./"):
                    sources.add(volume.split(":", 1)[0].removeprefix("./"))
        return sorted(sources)

    def make_sandbox_sources(self, root: Path) -> dict[str, str]:
        src = root / "sandbox-sources"
        src.mkdir(parents=True, exist_ok=True)
        runsc = src / "runsc"
        runsc.write_bytes(b"#!/bin/sh\necho fake-runsc\n")
        runsc.chmod(0o755)
        rootfs = src / "rootfs.tar.gz"
        with tarfile.open(rootfs, "w:gz") as archive:
            data = b"#!/bin/sh\n"
            info = tarfile.TarInfo("bin/python3.12")
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("bin/python")
            link.type = tarfile.SYMTYPE
            link.linkname = "python3.12"
            archive.addfile(link)
        msb_tar = src / "sandbox-image.tar"
        with tarfile.open(msb_tar, "w") as archive:
            payload = b'{"schemaVersion":2}\n'
            info = tarfile.TarInfo("manifest.json")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
        return {
            "DRAFT_RUNSC_BINARY": str(runsc),
            "DRAFT_GVISOR_ROOTFS_ARCHIVE": str(rootfs),
            "DRAFT_MSB_OCI_ARCHIVE": str(msb_tar),
            "DRAFT_RUNSC_SHA256": hashlib.sha256(runsc.read_bytes()).hexdigest(),
        }

    def build_offline_package(self, root: Path, version: str = "0.1.0") -> Path:
        package = root / f"sextans-offline-{version}"
        package.mkdir(parents=True)
        for name in (".env.example", "CHANGELOG.md", "README.md", "VERSION"):
            shutil.copy2(ROOT / name, package / name)
        (package / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        shutil.copy2(ROOT / "docker-compose.yml", package / "docker-compose.yml")
        shutil.copytree(
            ROOT / "deploy",
            package / "deploy",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "._*"),
        )
        (package / "images.tar").write_bytes(b"offline images")
        staged = subprocess.run(
            [
                sys.executable,
                str(ROOT / "deploy/offline/sandbox_materials.py"),
                "stage",
                "--package-dir",
                str(package),
                "--image-ref",
                f"sextans-numerics:{version}",
            ],
            env={**os.environ, **self.make_sandbox_sources(root)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert staged.returncode == 0, staged.stderr
        manifest = PackageManifest.generate(version=version, images=[], directory=package)
        manifest.write(package / "manifest.json")
        manifest.write_checksums(package / "SHA256SUMS")
        return package

    def make_docker_stub(self, bin_dir: Path, existing_ipam: str | None = None) -> Path:
        bin_dir.mkdir(parents=True, exist_ok=True)
        msb = bin_dir / "msb"
        msb.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        msb.chmod(0o755)
        log = bin_dir / "docker.log"
        env_log = bin_dir / "docker-env.log"
        docker = bin_dir / "docker"
        if existing_ipam is None:
            inspect_lines = (
                'if [ "$1" = "network" ] && [ "$2" = "inspect" ]; then exit 1; fi\n'
            )
        else:
            inspect_lines = (
                'if [ "$1" = "network" ] && [ "$2" = "inspect" ]; then\n'
                f"  printf '%s\\n' '{existing_ipam}'\n"
                "  exit 0\n"
                "fi\n"
            )
        docker.write_text(
            f"#!/usr/bin/env bash\nprintf '%s|%s\\n' \"$PWD\" \"$*\" >> '{log}'\n"
            f"printf '%s|%s\\n' \"$*\" \"${{COMPOSE_IP_RANGE:-}}\" >> '{env_log}'\n"
            + inspect_lines
            + "exit 0\n",
            encoding="utf-8",
        )
        docker.chmod(0o755)
        return log

    def test_nginx_routes_frontend_api_sse_and_health(self) -> None:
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

    def test_admin_nginx_routes_api_health_and_spa_fallback(self) -> None:
        config = (ROOT / "deploy/compose/nginx/admin.conf").read_text(encoding="utf-8")
        assert "location /api/" in config
        assert "proxy_pass http://control-plane:8000;" in config
        assert "location = /healthz" in config
        assert "location = /readyz" in config
        assert "try_files $uri /index.html;" in config
        assert "log_format json_escape escape=json" in config
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in config

    def test_nginx_appends_peer_address_to_forwarded_for(self) -> None:
        config = (ROOT / "deploy/compose/nginx/nginx.conf").read_text(encoding="utf-8")
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in config
        assert "proxy_set_header X-Forwarded-For $remote_addr;" not in config
        assert "proxy_set_header X-Real-IP $remote_addr;" in config

    def test_compose_control_plane_trusts_only_the_static_nginx_address(self) -> None:
        compose = self.load_compose()
        ipam_config = compose["networks"]["edge"]["ipam"]["config"][0]
        assert ipam_config["subnet"] == "${COMPOSE_SUBNET:-172.28.0.0/24}"
        assert ipam_config["ip_range"] == "${COMPOSE_IP_RANGE:-172.28.0.128/25}"
        web_networks = compose["services"]["web"]["networks"]
        assert web_networks["edge"]["ipv4_address"] == "${WEB_EDGE_IP:-172.28.0.2}"
        admin_networks = compose["services"]["admin"]["networks"]
        assert admin_networks["edge"]["ipv4_address"] == "${ADMIN_EDGE_IP:-172.28.0.3}"
        env = compose["services"]["control-plane"]["environment"]
        assert env["TRUSTED_PROXY_CIDRS"] == (
            "${TRUSTED_PROXY_CIDRS:-"
            "${WEB_EDGE_IP:-172.28.0.2}/32,${ADMIN_EDGE_IP:-172.28.0.3}/32}"
        )
        trusted_default = env["TRUSTED_PROXY_CIDRS"]
        assert "/24" not in trusted_default
        assert "COMPOSE_SUBNET" not in trusted_default
        for service in (
            "agent-runtime",
            "compound-library",
            "molecule-properties",
            "knowledge",
            "formulation-rules",
            "experiment-templates",
            "numerics",
            "planning",
            "collaboration",
            "control-plane-celery-worker",
        ):
            environment = compose["services"][service].get("environment", {})
            assert "TRUSTED_PROXY_CIDRS" not in environment, service

    def test_env_example_documents_safe_trusted_proxy_defaults(self) -> None:
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        for name in (
            "COMPOSE_SUBNET",
            "COMPOSE_IP_RANGE",
            "WEB_EDGE_IP",
            "ADMIN_EDGE_IP",
            "ADMIN_HOST_PORT",
            "TRUSTED_PROXY_CIDRS",
        ):
            assert name in env_example, name
        assert "WEB_EDGE_IP=172.28.0.2" in env_example
        assert "ADMIN_EDGE_IP=172.28.0.3" in env_example
        assert "COMPOSE_IP_RANGE=172.28.0.128/25" in env_example
        assert "TRUSTED_PROXY_CIDRS=172.28.0.2/32" in env_example
        assert "TRUSTED_PROXY_CIDRS=172.28.0.0/24" not in env_example

    def test_deploy_readme_documents_proxy_support_matrix(self) -> None:
        readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
        for phrase in (
            "支持的代理拓扑",
            "不在支持矩阵内",
            "仅内置 nginx",
            "一层外部可信负载均衡",
            "$proxy_add_x_forwarded_for",
            "逐跳",
            "WEB_EDGE_IP",
            "::ffff:",
            "TRUSTED_PROXY_CIDRS",
        ):
            assert phrase in readme, f"deploy/README.md missing: {phrase}"
        assert "默认跟随该子网" not in readme
        assert "TRUSTED_PROXY_CIDRS` 默认跟随" not in readme

    def test_compose_session_run_lease_exceeds_default_run_timeout(self) -> None:
        compose = self.load_compose()
        env = compose["services"]["control-plane"]["environment"]
        assert env["SESSION_RUN_LEASE_SECONDS"] == "${SESSION_RUN_LEASE_SECONDS:-600}"
        assert (
            compose["services"]["agent-runtime"]["environment"]["RUN_TIMEOUT_SECONDS"]
            == "${RUN_TIMEOUT_SECONDS:-300}"
        )

    def test_all_scripts_pass_bash_syntax_check(self) -> None:
        for script in SCRIPTS:
            result = subprocess.run(
                ["bash", "-n", str(script)], capture_output=True, text=True, check=False
            )
            assert result.returncode == 0, f"{script}: {result.stderr}"

    def test_scripts_are_executable(self) -> None:
        for script in SCRIPTS:
            assert os.access(script, os.X_OK), f"{script} is not executable"

    def test_compose_config_is_valid(self) -> None:
        if shutil.which("docker") is None:
            pytest.skip("docker CLI not available")
        result = subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE_PATH), "config", "-q"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    def test_compose_services_use_json_file_logging_with_rotation(self) -> None:
        compose = self.load_compose()
        expected = {"driver": "json-file", "options": {"max-size": "50m", "max-file": "5"}}
        for name, service in compose["services"].items():
            assert service.get("logging") == expected, f"{name} logging config"

    def test_compose_long_running_services_have_healthchecks(self) -> None:
        compose = self.load_compose()
        one_shot = {
            "minio-permissions",
            "minio-init",
            "minio-mirror",
            "minio-restore",
            "operations",
        }
        for name, service in compose["services"].items():
            if name in one_shot:
                continue
            assert "healthcheck" in service, f"{name} is missing healthcheck"

    def test_compose_infrastructure_starts_before_application_services(self) -> None:
        compose = self.load_compose()
        services = compose["services"]
        control_plane_deps = services["control-plane"]["depends_on"]
        assert control_plane_deps["postgres"]["condition"] == "service_healthy"
        assert control_plane_deps["redis"]["condition"] == "service_healthy"
        assert control_plane_deps["minio-init"]["condition"] == "service_completed_successfully"
        assert "agent-runtime" not in control_plane_deps
        runtime_deps = services["agent-runtime"]["depends_on"]
        for dependency in (
            "postgres",
            "redis",
            "control-plane",
            "compound-library",
            "molecule-properties",
            "knowledge",
            "formulation-rules",
            "experiment-templates",
            "numerics",
            "planning",
        ):
            assert runtime_deps[dependency]["condition"] == "service_healthy"
        assert (
            services["knowledge-ingest"]["depends_on"]["knowledge"]["condition"]
            == "service_healthy"
        )
        assert services["web"]["depends_on"]["control-plane"]["condition"] == "service_healthy"
        for worker in ("control-plane-consumer",):
            assert services[worker]["depends_on"]["control-plane"]["condition"] == "service_healthy"
            assert services[worker]["depends_on"]["redis"]["condition"] == "service_healthy"

    def test_compose_workers_expose_health_ports(self) -> None:
        compose = self.load_compose()
        services = compose["services"]
        assert services["knowledge-ingest"]["environment"]["WORKER_PORT"] == "8010"
        assert "8010/healthz" in " ".join(services["knowledge-ingest"]["healthcheck"]["test"])
        assert "control-plane-outbox-relay" not in services
        assert services["control-plane-consumer"]["environment"]["CONSUMER_PORT"] == "8012"
        assert services["control-plane-consumer"]["environment"]["DB_CONN_MAX_AGE"] == "0"
        assert "8012/healthz" in " ".join(services["control-plane-consumer"]["healthcheck"]["test"])

    def test_control_plane_worker_dispatches_to_runtime_and_releases_db_connections(self) -> None:
        compose = self.load_compose()
        worker = compose["services"]["control-plane-celery-worker"]
        assert worker["environment"]["AGENT_RUNTIME_URL"] == "http://agent-runtime:8001"
        assert worker["environment"]["DB_CONN_MAX_AGE"] == "0"
        beat = compose["services"]["control-plane-celery-beat"]
        assert beat["environment"]["DB_CONN_MAX_AGE"] == "0"
        assert "--schedule=/tmp/celerybeat-schedule" in beat["entrypoint"]
        assert "celerybeat-schedule" in " ".join(beat["healthcheck"]["test"])

    def test_compose_postgres_enables_pgbackrest_wal_archiving(self) -> None:
        compose = self.load_compose()
        postgres = compose["services"]["postgres"]
        command = " ".join(str(part) for part in postgres["command"])
        assert "archive_mode=on" in command
        assert "pgbackrest --stanza=sextans archive-push %p" in command
        assert "max_connections=${POSTGRES_MAX_CONNECTIONS:-300}" in command
        volumes = " ".join(str(volume) for volume in postgres["volumes"])
        assert "pgbackrest.conf:/etc/pgbackrest/pgbackrest.conf:ro" in volumes
        assert "pgbackrest-repo:/var/lib/pgbackrest" in volumes
        assert postgres["build"]["dockerfile"] == "deploy/postgres/Dockerfile"

    def test_compose_monitoring_and_backup_profiles(self) -> None:
        compose = self.load_compose()
        services = compose["services"]
        assert services["prometheus"]["profiles"] == ["monitoring"]
        assert services["grafana"]["profiles"] == ["monitoring"]
        assert (
            services["prometheus"]["depends_on"]["control-plane"]["condition"]
            == "service_healthy"
        )
        assert services["grafana"]["depends_on"]["prometheus"]["condition"] == "service_healthy"
        assert services["minio-mirror"]["profiles"] == ["backup"]
        assert services["minio-restore"]["profiles"] == ["backup"]

    def test_compose_services_carry_service_name_and_version(self) -> None:
        compose = self.load_compose()
        services = compose["services"]
        for name in (
            "control-plane",
            "control-plane-celery-worker",
            "control-plane-celery-beat",
            "control-plane-consumer",
            "agent-runtime",
            "compound-library",
            "molecule-properties",
            "knowledge",
            "formulation-rules",
            "experiment-templates",
            "numerics",
            "planning",
            "solver-worker",
            "knowledge-ingest",
        ):
            env = services[name]["environment"]
            assert env["SERVICE_NAME"] == name
            assert "SEXTANS_VERSION" in env

    def test_build_package_dry_run_prints_packaging_steps(self, tmp_path) -> None:
        result = self.run_script(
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

    def test_install_dry_run_prints_load_compose_and_health_steps(self, tmp_path) -> None:
        package = tmp_path / "sextans-offline-0.1.0"
        package.mkdir()
        result = self.run_script(
            ROOT / "deploy/offline/install.sh", "--dry-run", "--package", str(package)
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "sha256sum -c SHA256SUMS" in output
        assert "manifest.py verify" in output
        assert "docker load -i" in output
        assert 'docker compose -p' in output and 'up -d --no-build' in output
        assert "healthcheck.py" in output
        assert "pgbackrest --stanza=sextans stanza-create" in output
        assert output.index("stanza-create") < output.index("manage.py migrate")
        assert output.index("healthcheck.py") < output.index("--profile operations")

    def test_install_dry_run_reserves_web_address_and_recreates_web(self, tmp_path) -> None:
        package = tmp_path / "sextans-offline-0.1.0"
        package.mkdir()
        result = self.run_script(
            ROOT / "deploy/offline/install.sh", "--dry-run", "--package", str(package)
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        load_index = output.index("docker load -i")
        network_create_index = output.index(
            "docker network create --driver bridge --subnet 172.28.0.0/24 "
            "--ip-range 172.28.0.128/25 "
            "--label com.docker.compose.project=sextans "
            "--label com.docker.compose.network=edge "
            "sextans_edge"
        )
        infra_up_index = output.index(
            "up -d --no-build --pull never --no-deps "
            "postgres redis minio-permissions minio"
        )
        infra_up_line = next(
            line
            for line in output.splitlines()
            if (
                "up -d --no-build --pull never --no-deps "
                "postgres redis minio-permissions minio"
            )
            in line
        )
        assert "minio-init" not in infra_up_line
        assert " web" not in infra_up_line
        infra_health_index = output.index("--services postgres,redis,minio")
        minio_init_index = output.index(
            "up -d --no-build --pull never --no-deps minio-init"
        )
        provision_index = output.index("03-existing-database-provisioning.sql")
        migrate_index = output.index("manage.py migrate")
        start_all_index = output.index("up -d --no-build --pull never\n")
        web_recreate_index = output.index("--no-deps --force-recreate web")
        admin_recreate_index = output.index("--no-deps --force-recreate admin")
        final_health_index = output.rindex("healthcheck.py --timeout")
        operations_index = output.index("--profile operations")
        assert (
            load_index
            < network_create_index
            < infra_up_index
            < infra_health_index
            < minio_init_index
            < provision_index
            < migrate_index
            < start_all_index
            < web_recreate_index
            < admin_recreate_index
            < final_health_index
            < operations_index
        )

    def test_install_reuses_matching_existing_edge_network(self, tmp_path: Path) -> None:
        package = self.build_offline_package(tmp_path / "stage")
        install_dir = tmp_path / "opt" / "sextans" / "0.1.0"
        stub_bin = tmp_path / "bin"
        docker_log = self.make_docker_stub(
            stub_bin,
            existing_ipam='[{"Subnet":"172.28.0.0/24","IPRange":"172.28.0.128/25"}]',
        )
        env = {**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"}
        result = self.run_script(
            ROOT / "deploy/offline/install.sh",
            "--package",
            str(package),
            "--install-dir",
            str(install_dir),
            "--skip-health",
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert "reusing existing compose network sextans_edge" in result.stdout
        docker_calls = docker_log.read_text(encoding="utf-8")
        assert "network inspect sextans_edge --format {{json .IPAM.Config}}" in docker_calls
        assert "network create " not in docker_calls
        env_log = (stub_bin / "docker-env.log").read_text(encoding="utf-8")
        assert "compose -p sextans up -d --no-build" in env_log
        for line in env_log.splitlines():
            if line.startswith("compose "):
                assert line.endswith("|172.28.0.128/25"), line

    def test_install_rejects_existing_edge_network_without_matching_ip_range(
        self, tmp_path: Path
    ) -> None:
        package = self.build_offline_package(tmp_path / "stage")
        install_dir = tmp_path / "opt" / "sextans" / "0.1.0"
        stub_bin = tmp_path / "bin"
        docker_log = self.make_docker_stub(
            stub_bin,
            existing_ipam='[{"Subnet":"172.28.0.0/24"}]',
        )
        env = {**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"}
        result = self.run_script(
            ROOT / "deploy/offline/install.sh",
            "--package",
            str(package),
            "--install-dir",
            str(install_dir),
            "--skip-health",
            env=env,
        )
        assert result.returncode != 0
        assert "existing compose network sextans_edge does not match" in result.stderr
        assert "docker network rm sextans_edge" in result.stderr
        assert "COMPOSE_IP_RANGE=172.28.0.128/25" in result.stderr
        docker_calls = docker_log.read_text(encoding="utf-8")
        assert "network inspect sextans_edge" in docker_calls
        assert "network create " not in docker_calls
        assert "compose -p sextans up -d" not in docker_calls

    def test_install_dry_run_targets_persistent_install_dir(self, tmp_path) -> None:
        package = tmp_path / "sextans-offline-0.1.0"
        package.mkdir()
        result = self.run_script(
            ROOT / "deploy/offline/install.sh", "--dry-run", "--package", str(package)
        )
        assert result.returncode == 0, result.stderr
        assert "/opt/sextans/0.1.0" in result.stdout
        (package / "VERSION").write_text("0.2.0\n", encoding="utf-8")
        result = self.run_script(
            ROOT / "deploy/offline/install.sh", "--dry-run", "--package", str(package)
        )
        assert result.returncode == 0, result.stderr
        assert "/opt/sextans/0.2.0" in result.stdout
        custom = tmp_path / "opt" / "sextans"
        result = self.run_script(
            ROOT / "deploy/offline/install.sh",
            "--dry-run",
            "--package",
            str(package),
            "--install-dir",
            str(custom),
        )
        assert result.returncode == 0, result.stderr
        assert str(custom) in result.stdout
        assert not custom.exists()
        env = {**os.environ, "SEXTANS_INSTALL_DIR": str(custom)}
        result = self.run_script(
            ROOT / "deploy/offline/install.sh", "--dry-run", "--package", str(package), env=env
        )
        assert result.returncode == 0, result.stderr
        assert str(custom) in result.stdout

    def test_install_from_tarball_persists_mount_targets_and_env(self, tmp_path) -> None:
        package = self.build_offline_package(tmp_path / "stage")
        tarball = tmp_path / "sextans-offline-0.1.0.tar.gz"
        with tarfile.open(tarball, "w:gz") as archive:
            archive.add(package, arcname=package.name)
        install_dir = tmp_path / "opt" / "sextans" / "0.1.0"
        stub_bin = tmp_path / "bin"
        docker_log = self.make_docker_stub(stub_bin)
        env = {**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"}
        result = self.run_script(
            ROOT / "deploy/offline/install.sh",
            "--package",
            str(tarball),
            "--install-dir",
            str(install_dir),
            "--skip-health",
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert (install_dir / "docker-compose.yml").is_file()
        for relative in self.compose_relative_bind_mount_sources():
            assert (install_dir / relative).exists(), f"bind mount source missing: {relative}"
        env_file = install_dir / ".env"
        assert env_file.is_file()
        env_text = env_file.read_text(encoding="utf-8")
        assert "SEXTANS_VERSION=0.1.0" in env_text
        assert "DJANGO_SECRET_KEY=change-me" in env_text
        docker_calls = docker_log.read_text(encoding="utf-8")
        assert f"{install_dir}|compose -p sextans up -d --no-build" in docker_calls
        network_create = (
            "network create --driver bridge --subnet 172.28.0.0/24 "
            "--ip-range 172.28.0.128/25 "
            "--label com.docker.compose.project=sextans "
            "--label com.docker.compose.network=edge "
            "sextans_edge"
        )
        assert network_create in docker_calls
        assert docker_calls.index("load -i") < docker_calls.index(network_create)
        assert docker_calls.index(network_create) < docker_calls.index(
            "up -d --no-build --pull never --no-deps postgres redis minio-permissions minio"
        )
        assert "postgres redis minio-permissions minio web" not in docker_calls
        assert docker_calls.index(
            "up -d --no-build --pull never --no-deps postgres redis minio-permissions minio"
        ) < docker_calls.index("--no-deps minio-init")
        assert docker_calls.index("--no-deps minio-init") < docker_calls.index(
            "/docker-entrypoint-initdb.d/01-schemas.sql"
        )
        assert docker_calls.index("up -d --no-build --pull never\n") < docker_calls.index(
            "--no-deps --force-recreate web"
        )
        assert docker_calls.index("--no-deps --force-recreate web") < docker_calls.index(
            "--profile operations"
        )
        for mount in (
            "/docker-entrypoint-initdb.d/01-schemas.sql",
            "/docker-entrypoint-initdb.d/04-mcp-databases.sql",
            "/etc/pgbackrest/pgbackrest.conf",
        ):
            assert (
                f"{install_dir}|compose -p sextans exec -T postgres test -f {mount}"
                in docker_calls
            )
        assert str(install_dir / "images.tar") in docker_calls
        assert (
            f"{install_dir}|compose -p sextans exec -T -u postgres postgres "
            "pgbackrest --stanza=sextans stanza-create"
        ) in docker_calls
        installer = (ROOT / "deploy/offline/install.sh").read_text(encoding="utf-8")
        assert (
            "< '${DEPLOY_DIR}/deploy/compose/initdb/03-existing-database-provisioning.sql'"
            in installer
        )
        assert (
            "< '${DEPLOY_DIR}/deploy/compose/initdb/04-mcp-databases.sql'" in installer
        )
        assert installer.index("04-mcp-databases.sql") < installer.index("alembic upgrade head")
        assert "< '${DEPLOY_DIR}/deploy/compose/initdb/02-runtime-least-privilege.sql'" in installer

    def test_reinstall_preserves_env_values_and_updates_version(self, tmp_path) -> None:
        install_dir = tmp_path / "opt" / "sextans" / "current"
        stub_bin = tmp_path / "bin"
        self.make_docker_stub(stub_bin)
        env = {**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"}
        first = self.build_offline_package(tmp_path / "stage-1", "0.1.0")
        result = self.run_script(
            ROOT / "deploy/offline/install.sh",
            "--package",
            str(first),
            "--install-dir",
            str(install_dir),
            "--skip-health",
            env=env,
        )
        assert result.returncode == 0, result.stderr
        env_file = install_dir / ".env"
        env_text = env_file.read_text(encoding="utf-8")
        env_file.write_text(
            env_text.replace("DJANGO_SECRET_KEY=change-me", "DJANGO_SECRET_KEY=prod-secret"),
            encoding="utf-8",
        )
        backups = install_dir / "backups"
        backups.mkdir()
        (backups / "keep.txt").write_text("keep\n", encoding="utf-8")
        second = self.build_offline_package(tmp_path / "stage-2", "0.2.0")
        result = self.run_script(
            ROOT / "deploy/offline/install.sh",
            "--package",
            str(second),
            "--install-dir",
            str(install_dir),
            "--skip-health",
            env=env,
        )
        assert result.returncode == 0, result.stderr
        env_lines = env_file.read_text(encoding="utf-8").splitlines()
        assert "DJANGO_SECRET_KEY=prod-secret" in env_lines
        assert "SEXTANS_VERSION=0.2.0" in env_lines
        assert sum(line.startswith("SEXTANS_VERSION=") for line in env_lines) == 1
        assert (install_dir / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
        assert (backups / "keep.txt").read_text(encoding="utf-8") == "keep\n"

    def test_build_package_stamps_version_in_env_example(self, tmp_path) -> None:
        stub_bin = tmp_path / "bin"
        self.make_docker_stub(stub_bin)
        env = {
            **os.environ,
            "PATH": f"{stub_bin}:{os.environ['PATH']}",
            **self.make_sandbox_sources(tmp_path / "mat"),
        }
        dist = tmp_path / "dist"
        result = self.run_script(
            ROOT / "deploy/offline/build_package.sh",
            "--version",
            "0.2.0",
            "--output",
            str(dist),
            "--skip-build",
            env=env,
        )
        assert result.returncode == 0, result.stderr
        with tarfile.open(dist / "sextans-offline-0.2.0.tar.gz") as archive:
            env_example = archive.extractfile("sextans-offline-0.2.0/.env.example").read().decode()
            version = archive.extractfile("sextans-offline-0.2.0/VERSION").read().decode()
        assert "SEXTANS_VERSION=0.2.0" in env_example
        assert "SEXTANS_VERSION=0.1.0" not in env_example
        assert version == "0.2.0\n"

    def test_backup_dry_run_prints_pgbackrest_and_minio_mirror(self) -> None:
        result = self.run_script(ROOT / "deploy/backup/backup.sh", "--dry-run", "--type", "full")
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "pgbackrest --stanza=sextans" in output
        assert "--type=full" in output
        assert "minio-mirror" in output

    def test_restore_dry_run_prints_pitr_restore_and_minio_restore(self) -> None:
        result = self.run_script(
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

    def test_upgrade_dry_run_prints_ordered_migrations_and_restarts(self, tmp_path) -> None:
        package = tmp_path / "sextans-offline-0.2.0"
        package.mkdir()
        (package / "VERSION").write_text("0.2.0\n", encoding="utf-8")
        (package / "CHANGELOG.md").write_text("## [0.2.0] - 2026-12-19\n", encoding="utf-8")
        result = self.run_script(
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
        assert "up -d --no-build --pull never --no-deps" in output
        assert "healthcheck.py" in output
        assert "smoke.sh" in output
        # Migrations run before services are restarted.
        assert output.index("manage.py migrate") < output.index(
            "up -d --no-build --pull never --no-deps"
        )
        # MCP servers restart before control-plane.
        assert output.index(
            "up -d --no-build --pull never --no-deps compound-library"
        ) < output.index("up -d --no-build --pull never --no-deps control-plane")

    def test_rollback_dry_run_prints_image_load_and_reverse_restart(self, tmp_path) -> None:
        package = tmp_path / "sextans-offline-0.1.0"
        package.mkdir()
        (package / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        result = self.run_script(
            ROOT / "deploy/upgrade/rollback.sh", "--dry-run", "--package", str(package)
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "manifest.py verify" in output
        assert "docker load -i" in output
        assert "up -d --no-build --pull never --no-deps" in output
        assert "healthcheck.py" in output
        assert "smoke.sh" in output
        assert output.index("up -d --no-build --pull never --no-deps web") < output.index(
            "up -d --no-build --pull never --no-deps control-plane"
        )

    def test_smoke_dry_run_prints_health_and_metrics_checks(self) -> None:
        result = self.run_script(ROOT / "deploy/upgrade/smoke.sh", "--dry-run")
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "/healthz" in output
        assert "/readyz" in output
        assert "/metrics" in output

    def test_prometheus_scrapes_every_service_with_metrics(self) -> None:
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
            "numerics:8014",
            "planning:8015",
            "collaboration:8008",
            "knowledge-ingest:8010",
            "control-plane-consumer:8012",
            "operations-exporter:8013",
        }
        assert "/etc/prometheus/alerts.yml" in config["rule_files"]

    def test_alert_rules_are_metadata_only_and_cover_durable_delivery(self) -> None:
        rules = yaml.safe_load((ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8"))
        assert isinstance(rules["groups"], list)
        assert {rule["alert"] for rule in rules["groups"][0]["rules"]} >= {
            "SextansArchiveWriteFailures",
            "SextansObjectCapacity",
            "SextansProjectionLag",
        }
        text = (ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8")
        for metric in (
            "sextans_archive_preflight_ok",
            "sextans_archive_pending_records",
            "sextans_archive_oldest_pending_seconds",
            "sextans_archive_reconciliation_anomalies",
            "sextans_archive_capacity_status",
            "sextans_inbox_backlog",
            "sextans_outbox_backlog",
            "sextans_projection_lag",
            'up{job="collaboration"}',
        ):
            assert metric in text

    def test_grafana_dashboard_covers_required_panels(self) -> None:
        dashboard = json.loads(
            (ROOT / "deploy/monitoring/grafana/dashboards/sextans.json").read_text(encoding="utf-8")
        )
        expressions = " ".join(
            target["expr"] for panel in dashboard["panels"] for target in panel.get("targets", [])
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
            (ROOT / "deploy/monitoring/grafana/provisioning/datasources/prometheus.yml").read_text(
                encoding="utf-8"
            )
        )
        assert datasource["datasources"][0]["url"] == "http://prometheus:9090"
        provider = yaml.safe_load(
            (ROOT / "deploy/monitoring/grafana/provisioning/dashboards/dashboards.yml").read_text(
                encoding="utf-8"
            )
        )
        assert provider["providers"][0]["options"]["path"] == "/var/lib/grafana/dashboards"

    def test_version_file_matches_changelog(self) -> None:
        version = VersionFile(ROOT / "VERSION").read()
        assert version == SemanticVersion.parse("0.7.0")
        assert Changelog(ROOT / "CHANGELOG.md").has_version(version)

    def test_deploy_docs_describe_persistent_tarball_install(self) -> None:
        deploy_readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
        for phrase in (
            "/opt/sextans/<version>",
            "--install-dir",
            "SEXTANS_INSTALL_DIR",
            "<install-dir>/.env",
        ):
            assert phrase in deploy_readme, f"deploy/README.md missing: {phrase}"

    def test_restore_drill_and_deploy_docs_exist(self) -> None:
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

    def test_final_acceptance_script_dry_run_plans_an_isolated_stack(self) -> None:
        result = self.run_script(
            ROOT / "deploy/acceptance/run_final_tree_acceptance.sh", "--dry-run"
        )
        assert result.returncode == 0, result.stderr
        assert "project: sextans-final-" in result.stdout
        assert "compose_subnet: 10." in result.stdout
        ports_line = next(
            line.strip() for line in result.stdout.splitlines() if line.strip().startswith("ports:")
        )
        assert "postgres=5432" not in ports_line
        assert "control-plane=8000" not in ports_line

    def test_final_acceptance_script_trusts_only_static_nginx_address(self) -> None:
        script = (
            ROOT / "deploy/acceptance/run_final_tree_acceptance.sh"
        ).read_text(encoding="utf-8")
        assert 'WEB_EDGE_IP="10.${SUBNET_SECOND}.${SUBNET_THIRD}.2"' in script
        assert "export WEB_EDGE_IP\n" in script
        assert 'ADMIN_EDGE_IP="10.${SUBNET_SECOND}.${SUBNET_THIRD}.3"' in script
        assert 'export TRUSTED_PROXY_CIDRS="${WEB_EDGE_IP}/32,${ADMIN_EDGE_IP}/32"' in script
        assert "WEB_EDGE_IP=${WEB_EDGE_IP}" in script
        assert "ADMIN_EDGE_IP=${ADMIN_EDGE_IP}" in script
        assert "TRUSTED_PROXY_CIDRS=${COMPOSE_SUBNET}" not in script

    def test_final_acceptance_script_refuses_shared_projects(self) -> None:
        for project in ("sextans", "sextans124fresh11"):
            result = self.run_script(
                ROOT / "deploy/acceptance/run_final_tree_acceptance.sh",
                "--project",
                project,
                "--dry-run",
            )
            assert result.returncode == 2
            assert "refusing shared" in result.stderr

    def test_final_acceptance_script_documents_the_isolated_cleanup_only(self) -> None:
        script = (
            ROOT / "deploy/acceptance/run_final_tree_acceptance.sh"
        ).read_text(encoding="utf-8")
        assert "docker compose -p ${PROJECT} -f ${INSTALL_FILE} down -v --remove-orphans" in script
        assert "never deletes the stack or volumes" in script
        assert "--verify-continued-work" in script
        assert "--create-smoke" in script

    def test_final_acceptance_script_trusts_real_e2e_origin_and_avoids_rate_limit_starvation(
        self,
    ) -> None:
        script = (
            ROOT / "deploy/acceptance/run_final_tree_acceptance.sh"
        ).read_text(encoding="utf-8")
        assert (
            'export CSRF_TRUSTED_ORIGINS="http://localhost:8080,'
            'http://localhost:${WEB_HOST_PORT},http://127.0.0.1:${WEB_HOST_PORT},'
            'http://localhost:${E2E_WEB_PORT},http://127.0.0.1:${E2E_WEB_PORT}"'
        ) in script
        assert 'export RATE_LIMIT_READ="10000,60"' in script
        assert 'export RATE_LIMIT_WRITE="1000,60"' in script
        assert "CSRF_TRUSTED_ORIGINS=${CSRF_TRUSTED_ORIGINS}" in script
        assert "RATE_LIMIT_READ=${RATE_LIMIT_READ}" in script
        assert "RATE_LIMIT_WRITE=${RATE_LIMIT_WRITE}" in script

    def test_install_and_upgrade_include_properties_migration_and_never_pull(self) -> None:
        for relative in ("deploy/offline/install.sh", "deploy/upgrade/upgrade.sh"):
            script = (ROOT / relative).read_text(encoding="utf-8")
            services = re.search(r"MCP_MIGRATION_SERVICES=\(([^)]*)\)", script)
            assert services and "molecule-properties" in services.group(1)
            if relative.endswith("install.sh"):
                quoted_project = chr(92) + '"${COMPOSE_PROJECT_NAME}' + chr(92) + '"'
                expected = f"compose -p {quoted_project} up -d --no-build --pull never"
                assert expected in script
            else:
                assert "up -d --no-build --pull never --no-deps" in script
            assert " run --pull never --rm " in script

    def test_install_applies_isolated_environment_before_first_compose_start(
        self, tmp_path
    ) -> None:
        package = self.build_offline_package(tmp_path / "stage")
        install_dir = tmp_path / "opt" / "fresh"
        override = tmp_path / "isolated.env"
        override.write_text(
            "CONTROL_PLANE_HOST_PORT=48010\nSEXTANS_VERSION=not-allowed\n", encoding="utf-8"
        )
        docker_log = self.make_docker_stub(tmp_path / "bin")
        env = {
            **os.environ,
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "COMPOSE_PROJECT_NAME": "fresh-project",
        }
        result = self.run_script(
            ROOT / "deploy/offline/install.sh",
            "--package",
            str(package),
            "--install-dir",
            str(install_dir),
            "--env-file",
            str(override),
            "--skip-health",
            env=env,
        )
        assert result.returncode == 0, result.stderr
        installed = (install_dir / ".env").read_text(encoding="utf-8")
        assert "CONTROL_PLANE_HOST_PORT=48010" in installed
        assert "SEXTANS_VERSION=not-allowed" not in installed
        assert "SEXTANS_VERSION=0.1.0" in installed
        assert (
            f"{install_dir}|compose -p fresh-project up"
            in docker_log.read_text(encoding="utf-8")
        )

    def test_build_package_uses_clean_staging_and_excludes_cache(self, tmp_path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == save ]]; then while [[ "$1" != -o ]]; do shift; done; '
            'printf images > "$2"; fi\n',
            encoding="utf-8",
        )
        docker.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            **self.make_sandbox_sources(tmp_path / "mat"),
        }
        result = self.run_script(
            ROOT / "deploy/offline/build_package.sh",
            "--version",
            "9.9.9-test",
            "--skip-build",
            "--output",
            str(tmp_path / "dist"),
            env=env,
        )
        assert result.returncode == 0, result.stderr
        with tarfile.open(tmp_path / "dist/sextans-offline-9.9.9-test.tar.gz") as archive:
            names = archive.getnames()
        prefix = "sextans-offline-9.9.9-test/"
        assert prefix + "deploy/operations/verify_restore.py" in names
        assert prefix + "deploy/compose/initdb/03-existing-database-provisioning.sql" in names
        assert prefix + "deploy/compose/initdb/04-mcp-databases.sql" in names
        assert not any("/deploy/deploy/" in name or "__pycache__" in name for name in names)
        assert not list((tmp_path / "dist").glob(".sextans-offline-*"))

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from offline.manifest import PackageManifest
from upgrade import deployment_sync
from upgrade.deployment_sync import DeploymentSync, DeploymentSyncError

ROOT = Path(__file__).resolve().parents[3]
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "._*")
RESTART_CONTROL_PLANE = "up -d --no-build --pull never --no-deps control-plane"

NEW_NETWORKS_BLOCK = (
    "networks:\n"
    "  edge:\n"
    "    ipam:\n"
    "      config:\n"
    "        - subnet: ${COMPOSE_SUBNET:-172.28.0.0/24}\n"
    "          ip_range: ${COMPOSE_IP_RANGE:-172.28.0.128/25}\n"
    "  internal:\n"
    "    internal: true\n"
    "  solver-net:\n"
    "    internal: true\n"
)
LEGACY_NETWORKS_BLOCK = (
    "networks:\n"
    "  default:\n"
    "    ipam:\n"
    "      config:\n"
    "        - subnet: ${COMPOSE_SUBNET:-172.28.0.0/24}\n"
    "  internal:\n"
    "    internal: true\n"
    "  edge:\n"
)
NEW_WEB_NETWORKS = (
    "    networks:\n"
    "      edge:\n"
    "        # Static address on the pinned edge subnet so TRUSTED_PROXY_CIDRS can pin\n"
    "        # this exact /32 instead of trusting every container on the network.\n"
    "        ipv4_address: ${WEB_EDGE_IP:-172.28.0.2}\n"
)
LEGACY_WEB_NETWORKS = "    networks: [edge]\n"
APP_SERVICES = (
    "compound-library",
    "molecule-properties",
    "knowledge",
    "formulation-rules",
    "experiment-templates",
    "memory",
    "numerics",
    "planning",
    "solver-worker",
    "control-plane",
    "collaboration",
    "agent-runtime",
    "control-plane-consumer",
    "control-plane-outbox-relay",
    "control-plane-celery-beat",
    "control-plane-celery-worker",
    "knowledge-ingest",
    "web",
    "operations-exporter",
)
APP_RESTART_SUFFIXES = tuple(f" --no-deps {service}" for service in APP_SERVICES)


class DeploymentFixture:
    """Builds an installed Sextans tree and a newer offline package for script tests."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._bin_dir = root / "bin"
        self._docker_log = root / "docker.log"
        self._docker_env_log = root / "docker-env.log"
        self._fixture_dir = root / "docker-fixtures"

    def apply_legacy_topology(self, compose: str) -> str:
        if NEW_NETWORKS_BLOCK not in compose or NEW_WEB_NETWORKS not in compose:
            raise AssertionError("compose topology anchors not found in docker-compose.yml")
        return compose.replace(NEW_NETWORKS_BLOCK, LEGACY_NETWORKS_BLOCK, 1).replace(
            NEW_WEB_NETWORKS, LEGACY_WEB_NETWORKS, 1
        )

    def make_docker_stub(
        self,
        fail_marker: str = "",
        networks: list[dict[str, object]] | None = None,
    ) -> Path:
        self._bin_dir.mkdir(parents=True, exist_ok=True)
        self._fixture_dir.mkdir(parents=True, exist_ok=True)
        network_payload = networks or []
        names = [str(entry["Name"]) for entry in network_payload]
        networks_file = self._fixture_dir / "networks.txt"
        networks_file.write_text(
            "\n".join(names) + ("\n" if names else ""), encoding="utf-8"
        )
        inspect_file = self._fixture_dir / "inspect.json"
        inspect_file.write_text(json.dumps(network_payload), encoding="utf-8")
        info_file = self._fixture_dir / "info.json"
        info_file.write_text(json.dumps({"DefaultAddressPools": []}), encoding="utf-8")
        docker = self._bin_dir / "docker"
        services = [
            "operations-exporter",
            "postgres",
            "redis",
            "minio",
            "compound-library",
            "molecule-properties",
            "knowledge",
            "formulation-rules",
            "experiment-templates",
            "memory",
            "numerics",
            "planning",
            "solver-worker",
            "collaboration",
            "agent-runtime",
            "control-plane",
            "control-plane-celery-worker",
            "control-plane-celery-beat",
            "control-plane-consumer",
            "control-plane-outbox-relay",
            "knowledge-ingest",
            "web",
        ]
        health = json.dumps(
            [{"Service": name, "State": "running", "Health": "healthy"} for name in services]
        )
        lines = [
            "#!/usr/bin/env bash",
            'compose_hash=""',
            'if [[ -n "${COMPOSE_FILE:-}" && -f "${COMPOSE_FILE}" ]]; then',
            '  compose_hash="$(python3 -c "import hashlib,sys; '
            "print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())"
            '" "${COMPOSE_FILE}")"',
            "fi",
            f'log="{self._docker_log}"',
            f'env_log="{self._docker_env_log}"',
            "printf '%s|%s|%s|%s\\n' \"$PWD\" \"${SEXTANS_VERSION:-}\" "
            '\"${compose_hash}\" \"$*\" >> \"$log\"',
            "printf '%s|%s\\n' \"$*\" \"${COMPOSE_IP_RANGE:-}\" >> \"$env_log\"",
        ]
        if fail_marker:
            lines.extend(
                [
                    f'if [[ "$*" == *"{fail_marker}"* ]]; then',
                    f'  echo "simulated docker failure: {fail_marker}" >&2',
                    "  exit 1",
                    "fi",
                ]
            )
        lines.extend(
            [
                'case "$1 $2" in',
                '  "network ls")',
                f"    cat '{networks_file}'",
                "    exit 0",
                "    ;;",
                '  "network inspect")',
                f"    cat '{inspect_file}'",
                "    exit 0",
                "    ;;",
                "esac",
                'if [[ "$1" == "info" ]]; then',
                f"  cat '{info_file}'",
                "  exit 0",
                "fi",
                'if [[ " $* " == *" ps "* ]]; then',
                f"  printf '%s\\n' '{health}'",
                "fi",
                "exit 0",
                "",
            ]
        )
        docker.write_text("\n".join(lines), encoding="utf-8")
        docker.chmod(0o755)
        curl = self._bin_dir / "curl"
        curl.write_text(
            "#!/usr/bin/env bash\nprintf 'sextans_build_info 1\\n'\nexit 0\n",
            encoding="utf-8",
        )
        curl.chmod(0o755)
        ip_command = self._bin_dir / "ip"
        ip_command.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        ip_command.chmod(0o755)
        netstat = self._bin_dir / "netstat"
        netstat.write_text(
            "#!/usr/bin/env bash\n"
            "printf 'Routing tables\\n\\nInternet:\\n"
            "Destination Gateway Flags Netif\\n'\n",
            encoding="utf-8",
        )
        netstat.chmod(0o755)
        return self._docker_log

    def make_install_dir(
        self,
        name: str = "install",
        version: str = "0.2.0",
        old_compose: bool = True,
        legacy_topology: bool = False,
    ) -> Path:
        install = self._root / name
        install.mkdir(parents=True)
        for filename in (".env.example", "CHANGELOG.md", "README.md"):
            shutil.copy2(ROOT / filename, install / filename)
        (install / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        shutil.copytree(ROOT / "deploy", install / "deploy", ignore=IGNORE)
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        if legacy_topology:
            compose = self.apply_legacy_topology(compose)
        if old_compose:
            compose = "\n".join(
                line
                for line in compose.splitlines()
                if "TRUSTED_PROXY_CIDRS:" not in line
            )
            # The previous release did not yet ship the operations bind-mount payload.
            (install / "deploy/operations/preflight.py").unlink()
        (install / "docker-compose.yml").write_text(compose + "\n", encoding="utf-8")
        return install

    def write_production_env(
        self, install: Path, version: str = "0.2.0", extra: str = ""
    ) -> str:
        content = (
            "# production configuration\n"
            "COMPOSE_PROJECT_NAME=sextans-prod\n"
            f"SEXTANS_VERSION={version}\n"
            "DJANGO_DEBUG=false\n"
            "ALLOW_DEV_DEFAULTS=false\n"
            "POSTGRES_PASSWORD=prod-db-secret\n"
            "TRUSTED_PROXY_CIDRS=10.9.0.0/16\n"
            f"{extra}"
        )
        (install / ".env").write_text(content, encoding="utf-8")
        return content

    def build_package(
        self,
        name: str = "package",
        version: str = "0.3.0",
        old_release: bool = False,
        legacy_topology: bool = False,
    ) -> Path:
        package = self._root / f"sextans-offline-{version}"
        package.mkdir(parents=True)
        for filename in (".env.example", "CHANGELOG.md", "README.md"):
            shutil.copy2(ROOT / filename, package / filename)
        (package / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        shutil.copy2(ROOT / "docker-compose.yml", package / "docker-compose.yml")
        shutil.copytree(ROOT / "deploy", package / "deploy", ignore=IGNORE)
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        if legacy_topology:
            compose = self.apply_legacy_topology(compose)
        if old_release:
            compose = "\n".join(
                line for line in compose.splitlines() if "TRUSTED_PROXY_CIDRS:" not in line
            )
            for removable in (
                "deploy/operations/preflight.py",
                "deploy/offline/subnet_preflight.py",
                "deploy/upgrade/network_topology.py",
                "deploy/upgrade/deployment_sync.py",
            ):
                target = package / removable
                if target.exists():
                    target.unlink()
        (package / "docker-compose.yml").write_text(compose + "\n", encoding="utf-8")
        (package / "images.tar").write_bytes(b"offline images")
        manifest = PackageManifest.generate(version=version, images=[], directory=package)
        manifest.write(package / "manifest.json")
        manifest.write_checksums(package / "SHA256SUMS")
        return package

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "HOME": os.environ.get("HOME", ""),
            "PATH": f"{self._bin_dir}:{os.environ['PATH']}",
            "COMPOSE_PROJECT_NAME": "sextans-test",
        }
        if extra:
            env.update(extra)
        return env

    def run_script(
        self, script: Path, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script), *args],
            cwd=script.parents[2],
            capture_output=True,
            text=True,
            check=False,
            env=env or self.env(),
        )

    def compose_digest(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def compose_calls(self) -> list[dict[str, str]]:
        return [call for call in self.docker_calls() if call["args"].startswith("compose ")]

    def docker_env_ranges(self) -> list[dict[str, str]]:
        if not self._docker_env_log.exists():
            return []
        calls = []
        for line in self._docker_env_log.read_text(encoding="utf-8").splitlines():
            args, ip_range = line.split("|", 1)
            calls.append({"args": args, "compose_ip_range": ip_range})
        return calls

    def docker_calls(self) -> list[dict[str, str]]:
        if not self._docker_log.exists():
            return []
        calls = []
        for line in self._docker_log.read_text(encoding="utf-8").splitlines():
            cwd, version, compose_hash, args = line.split("|", 3)
            calls.append(
                {
                    "cwd": cwd,
                    "version": version,
                    "compose_hash": compose_hash,
                    "args": args,
                }
            )
        return calls


class TestUpgradeDeploymentSync:
    def test_upgrade_syncs_deploy_definitions_before_migrations_and_restarts(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir()
        fixture.write_production_env(install)
        package = fixture.build_package()
        new_compose_digest = fixture.compose_digest(package / "docker-compose.yml")

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr

        installed_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        assert "TRUSTED_PROXY_CIDRS:" in installed_compose
        assert (install / "deploy/operations/preflight.py").read_text(
            encoding="utf-8"
        ) == (ROOT / "deploy/operations/preflight.py").read_text(encoding="utf-8")
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.3.0"

        installed_env = (install / ".env").read_text(encoding="utf-8")
        expected_env = (
            "# production configuration\n"
            "COMPOSE_PROJECT_NAME=sextans-prod\n"
            "SEXTANS_VERSION=0.3.0\n"
            "DJANGO_DEBUG=false\n"
            "ALLOW_DEV_DEFAULTS=false\n"
            "POSTGRES_PASSWORD=prod-db-secret\n"
            "TRUSTED_PROXY_CIDRS=10.9.0.0/16\n"
        )
        assert installed_env == expected_env

        calls = fixture.docker_calls()
        migration_calls = [call for call in calls if "manage.py migrate" in call["args"]]
        assert migration_calls, calls
        assert {call["compose_hash"] for call in migration_calls} == {new_compose_digest}
        restart_calls = [
            call for call in calls if "up -d --no-build --pull never --no-deps" in call["args"]
        ]
        assert restart_calls
        assert {call["compose_hash"] for call in restart_calls} == {new_compose_digest}
        assert {call["version"] for call in migration_calls} == {"0.3.0"}
        provision_indices = [
            index
            for index, call in enumerate(calls)
            if "exec -T postgres sh -c" in call["args"]
        ]
        assert len(provision_indices) == 2
        assert {
            calls[index]["compose_hash"] for index in provision_indices
        } == {new_compose_digest}
        migration_indices = [
            index for index, call in enumerate(calls) if "manage.py migrate" in call["args"]
        ]
        assert provision_indices[0] < migration_indices[0]
        assert migration_indices[-1] < provision_indices[1]
        assert (install / ".sextans-previous-deploy/docker-compose.yml").is_file()
        assert (
            "TRUSTED_PROXY_CIDRS:"
            not in (install / ".sextans-previous-deploy/docker-compose.yml").read_text(
                encoding="utf-8"
            )
        )

    def test_manifest_verification_failure_leaves_installed_config_untouched(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir()
        env_before = fixture.write_production_env(install)
        package = fixture.build_package()
        compose = package / "docker-compose.yml"
        compose.write_text(
            compose.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8"
        )
        old_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "package verification failed" in result.stderr
        assert "were not changed" in result.stderr
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == old_compose
        assert not (install / "deploy/operations/preflight.py").exists()
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
        assert not (install / ".sextans-previous-deploy").exists()
        assert fixture.docker_calls() == []

    def test_copy_failure_reports_unchanged_install_and_skips_migrations(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir()
        env_before = fixture.write_production_env(install)
        old_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package()
        install.chmod(0o555)
        try:
            result = fixture.run_script(
                install / "deploy/upgrade/upgrade.sh",
                "--package",
                str(package),
                "--skip-backup",
                "--timeout",
                "1",
            )
        finally:
            install.chmod(0o755)
        assert result.returncode != 0
        assert "deploy sync failed" in result.stderr
        assert "installed files were not changed" in result.stderr
        assert "deployment definitions were not changed" in result.stderr
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == old_compose
        assert not (install / "deploy/operations/preflight.py").exists()
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        calls = fixture.docker_calls()
        assert not [call for call in calls if "manage.py migrate" in call["args"]]
        assert not [call for call in calls if " up " in f" {call['args']} "]

    def test_missing_production_env_refuses_to_sync_deployment_definitions(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir()
        old_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package()

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "missing" in result.stderr and ".env" in result.stderr
        assert "installed files were not changed" in result.stderr
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == old_compose
        assert not (install / ".env").exists()

    def test_env_without_version_gets_version_appended_and_mode_preserved(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir()
        env_path = install / ".env"
        env_path.write_text("PRODUCTION_SETTING=keep-me\n", encoding="utf-8")
        env_path.chmod(0o600)
        package = fixture.build_package()

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr
        assert env_path.read_text(encoding="utf-8") == (
            "PRODUCTION_SETTING=keep-me\nSEXTANS_VERSION=0.3.0\n"
        )
        assert env_path.stat().st_mode & 0o777 == 0o600

    def test_service_startup_failure_reports_recovery_and_saved_previous_definitions(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub(fail_marker=RESTART_CONTROL_PLANE)
        install = fixture.make_install_dir()
        fixture.write_production_env(install)
        package = fixture.build_package()

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "upgrade failed after deployment definitions were replaced with 0.3.0" in (
            result.stderr
        )
        assert "Previous deployment definitions (0.2.0) are saved in" in result.stderr
        assert "rollback.sh --package" in result.stderr
        assert "restore.sh --target-time" in result.stderr
        installed_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        assert "TRUSTED_PROXY_CIDRS:" in installed_compose
        assert (install / "deploy/operations/preflight.py").is_file()
        assert "SEXTANS_VERSION=0.3.0" in (install / ".env").read_text(encoding="utf-8")
        previous = install / ".sextans-previous-deploy/docker-compose.yml"
        assert previous.is_file()
        assert "TRUSTED_PROXY_CIDRS:" not in previous.read_text(encoding="utf-8")

    def test_upgrade_resets_compose_file_to_synced_install_definitions(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir()
        fixture.write_production_env(install)
        stale_compose = tmp_path / "stale-compose.yml"
        stale_compose.write_text(
            (install / "docker-compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        package = fixture.build_package()
        new_compose_digest = fixture.compose_digest(package / "docker-compose.yml")

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
            env=fixture.env({"COMPOSE_FILE": str(stale_compose)}),
        )
        assert result.returncode == 0, result.stderr
        calls = [
            call
            for call in fixture.docker_calls()
            if "manage.py migrate" in call["args"] or " up -d " in f" {call['args']} "
        ]
        assert calls
        assert {call["compose_hash"] for call in calls} == {new_compose_digest}
        assert all(str(install / "docker-compose.yml") in call["args"] for call in calls)

    def test_upgrade_dry_run_announces_definition_sync_before_migrations(
        self, tmp_path: Path
    ) -> None:
        package = tmp_path / "sextans-offline-0.2.0"
        package.mkdir()
        (package / "VERSION").write_text("0.2.0\n", encoding="utf-8")
        (package / "CHANGELOG.md").write_text("## [0.2.0] - 2026-12-19\n", encoding="utf-8")
        result = subprocess.run(
            [
                "bash",
                str(ROOT / "deploy/upgrade/upgrade.sh"),
                "--dry-run",
                "--package",
                str(package),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "sync verified deployment definitions" in output
        assert output.index("sync verified deployment definitions") < output.index(
            "manage.py migrate"
        )


class TestRollbackDeploymentSync:
    def test_rollback_restores_matching_deploy_definitions_env_and_version(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(version="0.3.0", old_compose=False)
        fixture.write_production_env(install, version="0.3.0")
        package = fixture.build_package(version="0.2.0", old_release=True)
        old_compose_digest = fixture.compose_digest(package / "docker-compose.yml")

        result = fixture.run_script(
            install / "deploy/upgrade/rollback.sh",
            "--package",
            str(package),
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr

        installed_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        assert "TRUSTED_PROXY_CIDRS:" not in installed_compose
        assert not (install / "deploy/operations/preflight.py").exists()
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
        assert (install / ".env").read_text(encoding="utf-8") == (
            "# production configuration\n"
            "COMPOSE_PROJECT_NAME=sextans-prod\n"
            "SEXTANS_VERSION=0.2.0\n"
            "DJANGO_DEBUG=false\n"
            "ALLOW_DEV_DEFAULTS=false\n"
            "POSTGRES_PASSWORD=prod-db-secret\n"
            "TRUSTED_PROXY_CIDRS=10.9.0.0/16\n"
        )
        assert (
            install / ".sextans-previous-deploy/docker-compose.yml"
        ).read_text(encoding="utf-8").find("TRUSTED_PROXY_CIDRS:") >= 0

        calls = fixture.docker_calls()
        restart_calls = [
            (
                index,
                call,
            )
            for index, call in enumerate(calls)
            if "up -d --no-build --pull never --no-deps" in call["args"]
        ]
        assert restart_calls
        assert {call["compose_hash"] for _, call in restart_calls} == {old_compose_digest}
        assert {call["version"] for _, call in restart_calls} == {"0.2.0"}
        restart_args = [call["args"] for _, call in restart_calls]
        assert restart_args.index(
            "compose -p sextans-test -f "
            f"{install}/docker-compose.yml up -d --no-build --pull never --no-deps web"
        ) < restart_args.index(
            "compose -p sextans-test -f "
            f"{install}/docker-compose.yml up -d --no-build --pull never --no-deps control-plane"
        )
        assert not [
            call
            for call in calls
            if " down " in f" {call['args']} " or "down -v" in call["args"]
        ]
        assert "rolled back 0.3.0 -> 0.2.0" in result.stdout

    def test_rollback_verification_failure_leaves_install_untouched(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(version="0.3.0", old_compose=False)
        env_before = fixture.write_production_env(install, version="0.3.0")
        new_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package(version="0.2.0", old_release=True)
        (package / "images.tar").write_bytes(b"tampered images")
        (package / "VERSION").write_text("0.2.0\n", encoding="utf-8")

        result = fixture.run_script(
            install / "deploy/upgrade/rollback.sh",
            "--package",
            str(package),
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "package verification failed" in result.stderr
        assert "were not changed" in result.stderr
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == new_compose
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        assert (install / "deploy/operations/preflight.py").is_file()
        assert fixture.docker_calls() == []

    def test_rollback_failure_reports_recovery_after_definitions_were_synced(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub(fail_marker=RESTART_CONTROL_PLANE)
        install = fixture.make_install_dir(version="0.3.0", old_compose=False)
        fixture.write_production_env(install, version="0.3.0")
        package = fixture.build_package(version="0.2.0", old_release=True)

        result = fixture.run_script(
            install / "deploy/upgrade/rollback.sh",
            "--package",
            str(package),
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "rollback failed after deployment definitions were replaced with 0.2.0" in (
            result.stderr
        )
        assert "Previous deployment definitions (0.3.0) are saved in" in result.stderr
        assert "upgrade.sh --package" in result.stderr
        assert ".sextans-previous-deploy" in result.stderr


class TestDeploymentSyncTransaction:
    def test_swap_failure_restores_previous_definitions_and_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        install = fixture.make_install_dir()
        env_before = fixture.write_production_env(install)
        old_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package()
        original_replace = os.replace
        attempts: list[str] = []

        def flaky_replace(source: object, target: object) -> None:
            attempts.append(str(target))
            if len(attempts) == 3:
                raise OSError("simulated replace failure")
            original_replace(source, target)

        monkeypatch.setattr(deployment_sync.os, "replace", flaky_replace)
        with pytest.raises(DeploymentSyncError, match="previous definitions restored"):
            DeploymentSync(package, install).run()

        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == old_compose
        assert not (install / "deploy/operations/preflight.py").exists()
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
        assert not list(install.glob(".sextans-sync-*"))
        assert not (install / ".sextans-previous-deploy").exists()

    def test_manifest_verification_failure_in_sync_helper_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        install = fixture.make_install_dir()
        env_before = fixture.write_production_env(install)
        old_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package()
        compose = package / "docker-compose.yml"
        compose.write_text(compose.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")

        with pytest.raises(DeploymentSyncError, match="failed manifest verification"):
            DeploymentSync(package, install).run()

        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == old_compose
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        assert not (install / ".sextans-previous-deploy").exists()

    def test_package_env_file_is_never_copied_over_production_env(self, tmp_path: Path) -> None:
        fixture = DeploymentFixture(tmp_path)
        install = fixture.make_install_dir()
        fixture.write_production_env(install)
        package = fixture.build_package()
        (package / ".env").write_text("ALLOW_DEV_DEFAULTS=true\nSEXTANS_VERSION=9.9.9\n")
        manifest = PackageManifest.generate(version="0.3.0", images=[], directory=package)
        manifest.write(package / "manifest.json")
        manifest.write_checksums(package / "SHA256SUMS")

        DeploymentSync(package, install).run()

        installed_env = (install / ".env").read_text(encoding="utf-8")
        assert "ALLOW_DEV_DEFAULTS=false" in installed_env
        assert "SEXTANS_VERSION=0.3.0" in installed_env
        assert "ALLOW_DEV_DEFAULTS=true" not in installed_env
        assert "9.9.9" not in installed_env


class TestUpgradeNetworkTopologyChange:
    def test_upgrade_recreates_networks_when_compose_topology_changes(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub(
            networks=[
                {
                    "Name": "sextans-test_default",
                    "IPAM": {"Config": [{"Subnet": "172.28.0.0/24"}]},
                    "Labels": {
                        "com.docker.compose.project": "sextans-test",
                        "com.docker.compose.network": "default",
                    },
                },
                {
                    "Name": "sextans-test_edge",
                    "IPAM": {"Config": [{"Subnet": "172.29.0.0/24"}]},
                    "Labels": {
                        "com.docker.compose.project": "sextans-test",
                        "com.docker.compose.network": "edge",
                    },
                },
            ]
        )
        install = fixture.make_install_dir(legacy_topology=True)
        fixture.write_production_env(install)
        legacy_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package()
        new_compose_digest = fixture.compose_digest(package / "docker-compose.yml")

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr
        assert "compose network topology changed:" in result.stdout
        assert "network 'default' removed" in result.stdout
        assert "172.28.0.0/24" in result.stdout
        assert "down --remove-orphans" in result.stdout
        assert "named volumes are preserved" in result.stdout

        calls = fixture.docker_calls()
        args_list = [call["args"] for call in calls]
        down_indices = [i for i, args in enumerate(args_list) if " down " in f" {args} "]
        assert len(down_indices) == 1
        down_index = down_indices[0]
        assert args_list[down_index] == (
            f"compose -p sextans-test -f "
            f"{install}/.sextans-previous-deploy/docker-compose.yml down --remove-orphans"
        )
        assert " -v " not in f" {args_list[down_index]} "
        assert "--volumes" not in args_list[down_index]

        network_create_indices = [
            i for i, args in enumerate(args_list) if args.startswith("network create ")
        ]
        assert len(network_create_indices) == 1
        network_create_index = network_create_indices[0]
        assert args_list[network_create_index] == (
            "network create --driver bridge --subnet 172.28.0.0/24 "
            "--ip-range 172.28.0.128/25 "
            "--label com.docker.compose.project=sextans-test "
            "--label com.docker.compose.network=edge "
            "sextans-test_edge"
        )
        infra_up_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(
                " up -d --no-build --pull never --no-deps "
                "postgres redis minio-permissions minio"
            )
        ]
        assert len(infra_up_indices) == 1
        infra_up_index = infra_up_indices[0]
        assert args_list[infra_up_index] == (
            f"compose -p sextans-test -f {install}/docker-compose.yml "
            "up -d --no-build --pull never --no-deps "
            "postgres redis minio-permissions minio"
        )
        assert "minio-init" not in args_list[infra_up_index]
        minio_init_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(" up -d --no-build --pull never --no-deps minio-init")
        ]
        assert len(minio_init_indices) == 1
        minio_init_index = minio_init_indices[0]
        assert args_list[minio_init_index] == (
            f"compose -p sextans-test -f {install}/docker-compose.yml "
            "up -d --no-build --pull never --no-deps minio-init"
        )

        provision_indices = [
            i for i, args in enumerate(args_list) if "exec -T postgres sh -c" in args
        ]
        migration_indices = [
            i for i, args in enumerate(args_list) if "manage.py migrate" in args
        ]
        restart_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(APP_RESTART_SUFFIXES)
        ]
        web_recreate_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(" up -d --no-build --pull never --no-deps --force-recreate web")
        ]
        assert len(web_recreate_indices) == 1
        web_recreate_index = web_recreate_indices[0]
        assert args_list[web_recreate_index] == (
            f"compose -p sextans-test -f {install}/docker-compose.yml "
            "up -d --no-build --pull never --no-deps --force-recreate web"
        )
        ps_indices = [i for i, args in enumerate(args_list) if " ps --format json" in args]
        load_indices = [i for i, args in enumerate(args_list) if args.startswith("load -i ")]
        assert provision_indices and migration_indices and restart_indices
        assert load_indices and load_indices[0] < down_index
        assert (
            down_index
            < network_create_index
            < infra_up_index
            < ps_indices[0]
            < minio_init_index
            < provision_indices[0]
        )
        assert provision_indices[0] < migration_indices[0]
        assert migration_indices[-1] < restart_indices[0]
        assert restart_indices[-1] < web_recreate_index < ps_indices[-1]
        assert not any(args.endswith(" --no-deps web") for args in args_list)
        for index in [
            down_index,
            network_create_index,
            infra_up_index,
            minio_init_index,
            *provision_indices,
            *migration_indices,
            *restart_indices,
            web_recreate_index,
        ]:
            assert calls[index]["compose_hash"] == new_compose_digest
        preflight_indices = [
            i
            for i, args in enumerate(args_list)
            if args.startswith("network ls") or args.startswith("network inspect")
        ]
        assert preflight_indices and preflight_indices[0] < load_indices[0]

        installed_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        assert installed_compose == (package / "docker-compose.yml").read_text(encoding="utf-8")
        assert "ipv4_address: ${WEB_EDGE_IP:-172.28.0.2}" in installed_compose
        previous_compose = (
            install / ".sextans-previous-deploy/docker-compose.yml"
        ).read_text(encoding="utf-8")
        assert previous_compose == legacy_compose
        assert "  default:" in previous_compose
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.3.0"

    def test_upgrade_uses_configured_compose_ip_range_and_exports_it(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(legacy_topology=True)
        fixture.write_production_env(
            install,
            extra=(
                "COMPOSE_SUBNET=10.231.90.0/24\n"
                "COMPOSE_IP_RANGE=10.231.90.192/26\n"
                "WEB_EDGE_IP=10.231.90.2\n"
            ),
        )
        package = fixture.build_package()

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr
        calls = fixture.docker_calls()
        args_list = [call["args"] for call in calls]
        network_create_indices = [
            i for i, args in enumerate(args_list) if args.startswith("network create ")
        ]
        assert len(network_create_indices) == 1
        assert args_list[network_create_indices[0]] == (
            "network create --driver bridge --subnet 10.231.90.0/24 "
            "--ip-range 10.231.90.192/26 "
            "--label com.docker.compose.project=sextans-test "
            "--label com.docker.compose.network=edge "
            "sextans-test_edge"
        )
        env_ranges = fixture.docker_env_ranges()
        create_env = [
            entry
            for entry in env_ranges
            if entry["args"].startswith("network create ")
        ]
        assert create_env and create_env[0]["compose_ip_range"] == "10.231.90.192/26"
        compose_env = [
            entry for entry in env_ranges if entry["args"].startswith("compose ")
        ]
        assert compose_env
        assert all(
            entry["compose_ip_range"] == "10.231.90.192/26" for entry in compose_env
        )

    def test_upgrade_refuses_custom_subnet_without_compose_ip_range(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(legacy_topology=True)
        fixture.write_production_env(
            install,
            extra="COMPOSE_SUBNET=10.231.90.0/24\nWEB_EDGE_IP=10.231.90.2\n",
        )
        package = fixture.build_package()
        compose_before = (install / "docker-compose.yml").read_text(encoding="utf-8")
        env_before = (install / ".env").read_text(encoding="utf-8")

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "COMPOSE_IP_RANGE=10.231.90.128/25" in result.stderr
        assert "preflight failed" in result.stderr
        assert "were not changed" in result.stderr
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == compose_before
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        args_list = [call["args"] for call in fixture.docker_calls()]
        assert not any(args.startswith("compose ") for args in args_list)
        assert not any(args.startswith("load -i ") for args in args_list)

    def test_upgrade_dry_run_plans_topology_rebuild_between_sync_and_migrations(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(legacy_topology=True)
        fixture.write_production_env(install)
        package = fixture.build_package()

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--dry-run",
            "--package",
            str(package),
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "compose network topology changed:" in output
        assert "[dry-run]" in output
        preflight_index = output.index("subnet_preflight.py")
        assert "--ignore-project-networks" in output[preflight_index:]
        sync_index = output.index("sync verified deployment definitions")
        down_index = output.index("down --remove-orphans")
        network_create_index = output.index(
            "docker network create --driver bridge --subnet 172.28.0.0/24 "
            "--ip-range 172.28.0.128/25 "
            "--label com.docker.compose.project=sextans-test "
            "--label com.docker.compose.network=edge "
            "sextans-test_edge"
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
        restart_index = output.index(
            "up -d --no-build --pull never --no-deps compound-library"
        )
        web_recreate_index = output.index("--no-deps --force-recreate web")
        assert (
            sync_index
            < down_index
            < network_create_index
            < infra_up_index
            < infra_health_index
            < minio_init_index
            < provision_index
            < migrate_index
            < restart_index
            < web_recreate_index
        )
        assert output.rindex("--no-deps operations-exporter") < web_recreate_index
        assert "--no-deps web" not in output
        down_line = next(
            line
            for line in output.splitlines()
            if line.startswith("[dry-run] ") and "down --remove-orphans" in line
        )
        assert down_line.startswith("[dry-run] ")
        assert f"{install}/.sextans-previous-deploy/docker-compose.yml" in down_line
        assert " -v " not in f" {down_line} "
        assert "--volumes" not in down_line
        assert fixture.docker_calls() == []

    def test_upgrade_topology_compare_failure_aborts_before_any_change(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(legacy_topology=True)
        env_before = fixture.write_production_env(install)
        old_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package()
        (package / "docker-compose.yml").write_text(
            "services:\n  web:\n    image: sextans-web:0.3.0\n", encoding="utf-8"
        )
        manifest = PackageManifest.generate(version="0.3.0", images=[], directory=package)
        manifest.write(package / "manifest.json")
        manifest.write_checksums(package / "SHA256SUMS")

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "network topology comparison failed" in result.stderr
        assert "nothing was changed" in result.stderr
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == old_compose
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
        assert not (install / ".sextans-previous-deploy").exists()
        assert fixture.docker_calls() == []

    def test_upgrade_topology_change_preflight_failure_aborts_before_stopping_services(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub(
            networks=[
                {
                    "Name": "corp-vpn",
                    "IPAM": {"Config": [{"Subnet": "172.28.0.0/16"}]},
                    "Labels": None,
                },
                {
                    "Name": "sextans-test_default",
                    "IPAM": {"Config": [{"Subnet": "172.28.0.0/24"}]},
                    "Labels": {
                        "com.docker.compose.project": "sextans-test",
                        "com.docker.compose.network": "default",
                    },
                },
            ]
        )
        install = fixture.make_install_dir(legacy_topology=True)
        env_before = fixture.write_production_env(install)
        old_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package()

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "preflight failed" in result.stderr
        assert "corp-vpn" in result.stderr
        assert "were not changed" in result.stderr
        args_list = [call["args"] for call in fixture.docker_calls()]
        assert not [args for args in args_list if " down " in f" {args} "]
        assert not [args for args in args_list if " up -d " in f" {args} "]
        assert not [args for args in args_list if args.startswith("load -i ")]
        assert any(args.startswith("network inspect") for args in args_list)
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == old_compose
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
        assert not (install / ".sextans-previous-deploy").exists()

    def test_topology_rebuild_failure_reports_volume_preserving_recovery(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub(fail_marker=RESTART_CONTROL_PLANE)
        install = fixture.make_install_dir(legacy_topology=True)
        fixture.write_production_env(install)
        package = fixture.build_package()

        result = fixture.run_script(
            install / "deploy/upgrade/upgrade.sh",
            "--package",
            str(package),
            "--skip-backup",
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "upgrade failed after deployment definitions were replaced with 0.3.0" in (
            result.stderr
        )
        assert "down --remove-orphans" in result.stderr
        assert "Named data volumes were preserved" in result.stderr
        assert "re-run the upgrade" in result.stderr
        assert "rollback.sh --package" in result.stderr


class TestRollbackNetworkTopologyChange:
    def test_rollback_recreates_networks_when_compose_topology_changes(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub(
            networks=[
                {
                    "Name": "sextans-test_edge",
                    "IPAM": {"Config": [{"Subnet": "172.28.0.0/24"}]},
                    "Labels": {
                        "com.docker.compose.project": "sextans-test",
                        "com.docker.compose.network": "edge",
                    },
                },
            ]
        )
        install = fixture.make_install_dir(version="0.3.0", old_compose=False)
        fixture.write_production_env(install, version="0.3.0")
        modern_compose = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package(
            version="0.2.0", old_release=True, legacy_topology=True
        )
        old_compose_digest = fixture.compose_digest(package / "docker-compose.yml")

        result = fixture.run_script(
            install / "deploy/upgrade/rollback.sh",
            "--package",
            str(package),
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr
        assert "compose network topology changed:" in result.stdout
        assert "network 'default' added" in result.stdout
        assert "down --remove-orphans" in result.stdout
        assert "rolled back 0.3.0 -> 0.2.0" in result.stdout

        calls = fixture.docker_calls()
        args_list = [call["args"] for call in calls]
        down_indices = [i for i, args in enumerate(args_list) if " down " in f" {args} "]
        assert len(down_indices) == 1
        down_index = down_indices[0]
        assert args_list[down_index] == (
            f"compose -p sextans-test -f "
            f"{install}/.sextans-previous-deploy/docker-compose.yml down --remove-orphans"
        )
        assert " -v " not in f" {args_list[down_index]} "
        assert "--volumes" not in args_list[down_index]

        assert not any(args.startswith("network create ") for args in args_list)
        infra_up_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(
                " up -d --no-build --pull never --no-deps "
                "postgres redis minio-permissions minio"
            )
        ]
        assert len(infra_up_indices) == 1
        infra_up_index = infra_up_indices[0]
        assert args_list[infra_up_index] == (
            f"compose -p sextans-test -f {install}/docker-compose.yml "
            "up -d --no-build --pull never --no-deps "
            "postgres redis minio-permissions minio"
        )
        assert "minio-init" not in args_list[infra_up_index]
        minio_init_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(" up -d --no-build --pull never --no-deps minio-init")
        ]
        assert len(minio_init_indices) == 1
        minio_init_index = minio_init_indices[0]
        assert args_list[minio_init_index] == (
            f"compose -p sextans-test -f {install}/docker-compose.yml "
            "up -d --no-build --pull never --no-deps minio-init"
        )
        ps_indices = [i for i, args in enumerate(args_list) if " ps --format json" in args]
        restart_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(APP_RESTART_SUFFIXES)
        ]
        web_recreate_indices = [
            i
            for i, args in enumerate(args_list)
            if args.endswith(" up -d --no-build --pull never --no-deps --force-recreate web")
        ]
        assert len(web_recreate_indices) == 1
        web_recreate_index = web_recreate_indices[0]
        assert args_list[web_recreate_index] == (
            f"compose -p sextans-test -f {install}/docker-compose.yml "
            "up -d --no-build --pull never --no-deps --force-recreate web"
        )
        load_indices = [i for i, args in enumerate(args_list) if args.startswith("load -i ")]
        assert load_indices and load_indices[0] < down_index
        assert (
            down_index
            < infra_up_index
            < ps_indices[0]
            < minio_init_index
            < restart_indices[0]
        )
        assert restart_indices[-1] < web_recreate_index < ps_indices[-1]
        restart_args = [args_list[i] for i in restart_indices]
        control_plane_restart_index = restart_indices[
            restart_args.index(
                "compose -p sextans-test -f "
                f"{install}/docker-compose.yml up -d --no-build --pull never --no-deps "
                "control-plane"
            )
        ]
        assert control_plane_restart_index < web_recreate_index
        assert not any(args.endswith(" --no-deps web") for args in args_list)
        for index in [
            infra_up_index,
            minio_init_index,
            *restart_indices,
            web_recreate_index,
        ]:
            assert calls[index]["compose_hash"] == old_compose_digest

        installed = (install / "docker-compose.yml").read_text(encoding="utf-8")
        assert installed == (package / "docker-compose.yml").read_text(encoding="utf-8")
        assert "  default:" in installed
        previous = (
            install / ".sextans-previous-deploy/docker-compose.yml"
        ).read_text(encoding="utf-8")
        assert previous == modern_compose
        assert "ipv4_address: ${WEB_EDGE_IP:-172.28.0.2}" in previous
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"

    def test_rollback_dry_run_plans_topology_rebuild_between_sync_and_restarts(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(version="0.3.0", old_compose=False)
        fixture.write_production_env(install, version="0.3.0")
        package = fixture.build_package(
            version="0.2.0", old_release=True, legacy_topology=True
        )

        result = fixture.run_script(
            install / "deploy/upgrade/rollback.sh",
            "--dry-run",
            "--package",
            str(package),
            "--timeout",
            "1",
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "compose network topology changed:" in output
        sync_index = output.index("sync verified deployment definitions")
        down_index = output.index("down --remove-orphans")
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
        assert "docker network create" not in output
        infra_health_index = output.index("--services postgres,redis,minio")
        minio_init_index = output.index(
            "up -d --no-build --pull never --no-deps minio-init"
        )
        restart_index = output.index(
            "up -d --no-build --pull never --no-deps operations-exporter"
        )
        web_recreate_index = output.index("--no-deps --force-recreate web")
        assert (
            sync_index
            < down_index
            < infra_up_index
            < infra_health_index
            < minio_init_index
            < restart_index
            < web_recreate_index
        )
        assert output.rindex("--no-deps compound-library") < web_recreate_index
        assert "--no-deps web" not in output
        down_line = next(
            line
            for line in output.splitlines()
            if line.startswith("[dry-run] ") and "down --remove-orphans" in line
        )
        assert down_line.startswith("[dry-run] ")
        assert f"{install}/.sextans-previous-deploy/docker-compose.yml" in down_line
        assert fixture.docker_calls() == []

    def test_rollback_topology_compare_failure_leaves_install_untouched(
        self, tmp_path: Path
    ) -> None:
        fixture = DeploymentFixture(tmp_path)
        fixture.make_docker_stub()
        install = fixture.make_install_dir(version="0.3.0", old_compose=False)
        env_before = fixture.write_production_env(install, version="0.3.0")
        compose_before = (install / "docker-compose.yml").read_text(encoding="utf-8")
        package = fixture.build_package(
            version="0.2.0", old_release=True, legacy_topology=True
        )
        (package / "docker-compose.yml").write_text(
            "networks: [broken\n", encoding="utf-8"
        )
        manifest = PackageManifest.generate(version="0.2.0", images=[], directory=package)
        manifest.write(package / "manifest.json")
        manifest.write_checksums(package / "SHA256SUMS")

        result = fixture.run_script(
            install / "deploy/upgrade/rollback.sh",
            "--package",
            str(package),
            "--timeout",
            "1",
        )
        assert result.returncode != 0
        assert "network topology comparison failed" in result.stderr
        assert "nothing was changed" in result.stderr
        assert (install / "docker-compose.yml").read_text(encoding="utf-8") == compose_before
        assert (install / ".env").read_text(encoding="utf-8") == env_before
        assert (install / "VERSION").read_text(encoding="utf-8").strip() == "0.3.0"
        assert not (install / ".sextans-previous-deploy").exists()
        assert fixture.docker_calls() == []

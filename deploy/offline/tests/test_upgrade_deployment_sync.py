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


class DeploymentFixture:
    """Builds an installed Sextans tree and a newer offline package for script tests."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._bin_dir = root / "bin"
        self._docker_log = root / "docker.log"

    def make_docker_stub(self, fail_marker: str = "") -> Path:
        self._bin_dir.mkdir(parents=True, exist_ok=True)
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
            "printf '%s|%s|%s|%s\\n' \"$PWD\" \"${SEXTANS_VERSION:-}\" "
            '\"${compose_hash}\" \"$*\" >> \"$log\"',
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
        return self._docker_log

    def make_install_dir(
        self, name: str = "install", version: str = "0.2.0", old_compose: bool = True
    ) -> Path:
        install = self._root / name
        install.mkdir(parents=True)
        for filename in (".env.example", "CHANGELOG.md", "README.md"):
            shutil.copy2(ROOT / filename, install / filename)
        (install / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        shutil.copytree(ROOT / "deploy", install / "deploy", ignore=IGNORE)
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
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

    def write_production_env(self, install: Path, version: str = "0.2.0") -> str:
        content = (
            "# production configuration\n"
            "COMPOSE_PROJECT_NAME=sextans-prod\n"
            f"SEXTANS_VERSION={version}\n"
            "DJANGO_DEBUG=false\n"
            "ALLOW_DEV_DEFAULTS=false\n"
            "POSTGRES_PASSWORD=prod-db-secret\n"
            "TRUSTED_PROXY_CIDRS=10.9.0.0/16\n"
        )
        (install / ".env").write_text(content, encoding="utf-8")
        return content

    def build_package(
        self, name: str = "package", version: str = "0.3.0", old_release: bool = False
    ) -> Path:
        package = self._root / f"sextans-offline-{version}"
        package.mkdir(parents=True)
        for filename in (".env.example", "CHANGELOG.md", "README.md"):
            shutil.copy2(ROOT / filename, package / filename)
        (package / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        shutil.copy2(ROOT / "docker-compose.yml", package / "docker-compose.yml")
        shutil.copytree(ROOT / "deploy", package / "deploy", ignore=IGNORE)
        if old_release:
            compose = (package / "docker-compose.yml").read_text(encoding="utf-8")
            compose = "\n".join(
                line for line in compose.splitlines() if "TRUSTED_PROXY_CIDRS:" not in line
            )
            (package / "docker-compose.yml").write_text(compose + "\n", encoding="utf-8")
            (package / "deploy/operations/preflight.py").unlink()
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

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml
from offline.healthcheck import DEFAULT_SERVICES

ROOT = Path(__file__).resolve().parents[3]


class TestRestoreScript:
    def utc(self, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, 19, hour, minute, tzinfo=UTC)

    def info_payload(self, stop: datetime) -> str:
        return json.dumps(
            [
                {
                    "name": "sextans",
                    "status": {"code": 0, "message": "ok"},
                    "backup": [
                        {
                            "label": "20261219-080000F",
                            "type": "full",
                            "error": False,
                            "timestamp": {
                                "start": int(stop.timestamp()) - 60,
                                "stop": int(stop.timestamp()),
                            },
                        }
                    ],
                    "archive": [],
                }
            ]
        )

    def healthy_ps_payload(self) -> str:
        return json.dumps(
            [
                {"Service": service, "State": "running", "Health": "healthy"}
                for service in DEFAULT_SERVICES
            ]
        )

    def make_sandbox(self, tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
        root = tmp_path / "root"
        root.mkdir()
        shutil.copy2(ROOT / "VERSION", root / "VERSION")
        shutil.copy2(ROOT / "docker-compose.yml", root / "docker-compose.yml")
        (root / ".env").write_text("", encoding="utf-8")
        shutil.copytree(
            ROOT / "deploy",
            root / "deploy",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        log = tmp_path / "docker.log"
        info_json = tmp_path / "info.json"
        info_json.write_text(self.info_payload(self.utc(8)), encoding="utf-8")
        ps_json = tmp_path / "ps.json"
        ps_json.write_text(self.healthy_ps_payload(), encoding="utf-8")
        state = tmp_path / "state"
        state.mkdir()
        stub = bin_dir / "docker"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'%s\\n\' "$*" >> "${STUB_LOG}"\n'
            'cmd="$*"\n'
            'if [[ "$cmd" == *"pgbackrest"* && "$cmd" == *" info"* ]]; then\n'
            '  cat "${STUB_INFO_JSON}"\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *"pg_isready"* ]]; then\n'
            '  if [ -f "${STUB_STATE}/fail-pg-ready" ]; then exit 1; fi\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *"redis-cli ping"* ]]; then\n'
            '  if [ -f "${STUB_STATE}/fail-redis-ping" ]; then exit 1; fi\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *"pgbackrest"* && "$cmd" == *" restore"* ]]; then\n'
            '  if [ -f "${STUB_STATE}/fail-restore" ]; then exit 1; fi\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *"config --images"* ]]; then\n'
            '  if [ -n "${STUB_IMAGE_VERSION:-}" ]; then\n'
            "    echo sextans-control-plane:${STUB_IMAGE_VERSION}\n"
            "  fi\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *" up -d"* && -f "${STUB_STATE}/fail-up" ]]; then\n'
            '  if [ ! -f "${STUB_STATE}/rolled-back" ]; then\n'
            '    touch "${STUB_STATE}/rolled-back"; exit 1\n'
            "  fi\n"
            "fi\n"
            'if [[ "$cmd" == *"ps --format json"* ]]; then\n'
            '  cat "${STUB_PS_JSON}"\n'
            "  exit 0\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "STUB_INFO_JSON": str(info_json),
            "STUB_PS_JSON": str(ps_json),
            "STUB_STATE": str(state),
            "BACKUP_DIR": str(tmp_path / "sealed-backup"),
            "COMPOSE_ENV_FILES": str(root / ".env"),
            "COMPOSE_PROJECT_NAME": "restore-test",
        }
        backup_dir = tmp_path / "sealed-backup"
        (backup_dir / "minio").mkdir(parents=True)
        (backup_dir / "backup-manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "1",
                    "backup_id": "test-backup",
                    "postgres_backup_stop": "2026-12-19T08:00:00+00:00",
                    "postgres_backup_label": "20261219-080000F",
                    "objects": [],
                }
            ),
            encoding="utf-8",
        )
        return root, log, state, env

    def run_restore(
        self, root: Path,
        env: dict[str, str],
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(root / "deploy/backup/restore.sh"), *args],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            env={**env, **(extra_env or {})},
        )

    def docker_calls(self, log: Path) -> list[str]:
        if not log.exists():
            return []
        return [line for line in log.read_text(encoding="utf-8").splitlines() if line]

    def find_index(self, calls: list[str], needle: str) -> int:
        for index, call in enumerate(calls):
            if needle in call:
                return index
        raise AssertionError(f"no docker call containing {needle!r} in {calls!r}")

    def compose_application_services(self) -> list[str]:
        services = yaml.safe_load(
            (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        )["services"]
        one_shot = {"minio-permissions", "minio-init", "minio-mirror", "minio-restore"}
        infrastructure = {"postgres", "redis", "minio"}
        return sorted(
            name
            for name, service in services.items()
            if "profiles" not in service and name not in one_shot and name not in infrastructure
        )

    def test_restore_validates_before_stopping_and_snapshots_before_restoring(
        self, tmp_path
    ) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        result = self.run_restore(
            root,
            env,
            "--target-time",
            "2026-12-19 08:30:00+00",
            extra_env={"PG_READY_TIMEOUT": "5"},
        )
        assert result.returncode == 0, result.stderr
        assert "restore complete" in result.stdout
        calls = self.docker_calls(log)
        info_index = self.find_index(calls, "pgbackrest")
        info_call = calls[info_index]
        assert " info" in info_call
        assert "--user postgres" in info_call
        assert "--output=json" in info_call
        first_stop = self.find_index(calls, " stop ")
        assert info_index < first_stop, "validation must happen before services are stopped"

        stop_lines = [call for call in calls if " stop " in call]
        stopped = " ".join(stop_lines)
        for service in self.compose_application_services():
            assert f" {service}" in stopped, f"restore did not stop {service}"
        assert " stop postgres" in stopped
        assert " stop redis" in stopped

        snapshot_index = self.find_index(calls, "-czf /snapshot/pgdata.tar.gz")
        restore_index = self.find_index(calls, " --type=")
        assert first_stop < snapshot_index < restore_index
        restore_call = calls[restore_index]
        assert "--user postgres" in restore_call
        assert "--type=time" in restore_call
        assert "--set=20261219-080000F" in restore_call
        assert "--target=2026-12-19 08:30:00+00" in restore_call
        assert "--delta" in restore_call

        redis_snapshot = self.find_index(calls, "-czf /snapshot/redis.tar.gz")
        assert redis_snapshot < restore_index
        assert first_stop < redis_snapshot

        ready_index = self.find_index(calls, "pg_isready")
        flush_index = self.find_index(calls, "redis-cli FLUSHALL")
        up_index = self.find_index(calls, "up -d --no-build")
        assert restore_index < ready_index < flush_index < up_index
        assert self.find_index(calls, "verify_restore.py") < up_index
        assert self.find_index(calls, "ps --format json") > up_index
        provisioning_index = self.find_index(calls, "psql")
        migration_index = self.find_index(calls, "manage.py migrate")
        assert ready_index < provisioning_index < migration_index < up_index
        assert state.exists()

    def test_restore_rejects_invalid_target_time_before_stopping(self, tmp_path) -> None:
        root, log, _state, env = self.make_sandbox(tmp_path)
        result = self.run_restore(root, env, "--target-time", "not-a-time")
        assert result.returncode != 0
        assert "restore validation failed" in result.stderr
        assert not any(" stop " in call for call in self.docker_calls(log))

    def test_restore_rejects_target_time_before_available_backup(self, tmp_path) -> None:
        root, log, _state, env = self.make_sandbox(tmp_path)
        result = self.run_restore(root, env, "--target-time", "2026-12-19 07:00:00+00")
        assert result.returncode != 0
        assert "before earliest backup" in result.stderr
        assert not any(" stop " in call for call in self.docker_calls(log))

    def test_restore_rolls_back_pgdata_and_redis_when_pgbackrest_fails(self, tmp_path) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-restore").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(root, env)
        assert result.returncode != 0
        assert "rolling back" in result.stderr
        calls = self.docker_calls(log)
        snapshot_index = self.find_index(calls, "-czf /snapshot/pgdata.tar.gz")
        restore_index = self.find_index(calls, " --type=")
        rollback_pgdata_index = self.find_index(calls, "tar -xzf /snapshot/pgdata.tar.gz")
        assert snapshot_index < restore_index < rollback_pgdata_index
        redis_restore_calls = [
            call for call in calls if "tar -xzf /snapshot/redis.tar.gz -C /data" in call
        ]
        assert redis_restore_calls, "rollback must restore the Redis snapshot"
        rollback_redis_index = calls.index(redis_restore_calls[0])
        assert rollback_pgdata_index < rollback_redis_index
        up_indices = [index for index, call in enumerate(calls) if "up -d --no-build" in call]
        assert up_indices, "rollback must restart the stack"
        assert rollback_redis_index < up_indices[-1]
        assert not any("redis-cli FLUSHALL" in call for call in calls)

    def test_restore_waits_for_postgres_with_timeout_and_rolls_back(self, tmp_path) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-pg-ready").write_text("fail\n", encoding="utf-8")
        started = time.monotonic()
        result = self.run_restore(
            root,
            env,
            extra_env={"PG_READY_TIMEOUT": "0", "PG_READY_INTERVAL": "0"},
        )
        elapsed = time.monotonic() - started
        assert elapsed < 10
        assert result.returncode != 0
        assert "did not become ready" in result.stderr
        calls = self.docker_calls(log)
        assert any("pg_isready" in call for call in calls)
        assert any("tar -xzf /snapshot/pgdata.tar.gz" in call for call in calls)
        assert any("up -d --no-build" in call for call in calls)
        assert not any("redis-cli FLUSHALL" in call for call in calls)

    def test_restore_waits_for_redis_with_timeout_and_rolls_back(self, tmp_path) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-redis-ping").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(
            root,
            env,
            extra_env={"REDIS_READY_TIMEOUT": "0", "REDIS_READY_INTERVAL": "0"},
        )
        assert result.returncode != 0
        assert "redis did not become ready" in result.stderr
        calls = self.docker_calls(log)
        assert any("redis-cli ping" in call for call in calls)
        assert any("tar -xzf /snapshot/pgdata.tar.gz" in call for call in calls)
        assert not any("redis-cli FLUSHALL" in call for call in calls)

    def test_restore_uses_installed_offline_image_version(self, tmp_path) -> None:
        root, log, _state, env = self.make_sandbox(tmp_path)
        result = self.run_restore(
            root, env, extra_env={"SEXTANS_VERSION": "", "STUB_IMAGE_VERSION": "1.2.3-offline"}
        )
        assert result.returncode == 0, result.stderr
        calls = self.docker_calls(log)
        assert any("config --images" in call for call in calls)
        up = next(call for call in calls if " up -d" in call)
        assert " --pull never" in up
        assert " --pull never --pull never" not in up

    def test_restore_rolls_back_when_application_startup_fails(self, tmp_path) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-up").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(root, env)
        assert result.returncode != 0
        assert "application startup failed after restore" in result.stderr
        calls = self.docker_calls(log)
        startup = self.find_index(calls, " up -d")
        rollback_pgdata = self.find_index(calls, "tar -xzf /snapshot/pgdata.tar.gz")
        assert startup < rollback_pgdata
        assert any(" up -d " in call for call in calls[rollback_pgdata:])

    def test_default_restore_uses_sealed_label_and_immediate_promotion(self, tmp_path) -> None:
        root, log, _state, env = self.make_sandbox(tmp_path)
        result = self.run_restore(root, env)
        assert result.returncode == 0, result.stderr
        restore = next(
            call
            for call in self.docker_calls(log)
            if "--set=20261219-080000F" in call and "--type=" in call
        )
        assert "--set=20261219-080000F" in restore
        assert "--type=immediate" in restore
        assert "--target-action=promote" in restore
        assert "--type=default" not in restore

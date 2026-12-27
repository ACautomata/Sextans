from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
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
            '  if [ -f "${STUB_STATE}/fail-restore" ]; then\n'
            '    touch "${STUB_STATE}/restore-failed"\n'
            '    if [ -n "${STUB_REMOVE_SNAPSHOT:-}" ]; then rm -f "${STUB_REMOVE_SNAPSHOT}"; fi\n'
            "    exit 1\n"
            "  fi\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *"-czf /snapshot/redis.tar.gz"* ]]; then\n'
            '  if [ -f "${STUB_STATE}/fail-redis-snapshot" ]; then exit 1; fi\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *"--entrypoint tar postgres -czf -"* ]]; then\n'
            '  if [ -f "${STUB_STATE}/fail-pgdata-snapshot" ]; then exit 1; fi\n'
            "  printf 'stub-pgdata-archive\\n'\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$cmd" == *"--entrypoint tar postgres -tzf -"* ]]; then\n'
            '  if [ -f "${STUB_STATE}/fail-pgdata-verify" ]; then exit 1; fi\n'
            '  if [ -f "${STUB_STATE}/fail-rollback-verify" ] \\\n'
            '    && [ -f "${STUB_STATE}/restore-failed" ]; then exit 1; fi\n'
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
        df_stub = bin_dir / "df"
        df_stub.write_text(
            "#!/usr/bin/env bash\n"
            'if [ -f "${STUB_STATE}/df-available-kb" ]; then\n'
            '  kb="$(cat "${STUB_STATE}/df-available-kb")"\n'
            "else\n"
            "  kb=104857600\n"
            "fi\n"
            "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n'\n"
            'printf \'stub 209715200 0 %s 0%% /stub\\n\' "${kb}"\n',
            encoding="utf-8",
        )
        df_stub.chmod(0o755)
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

    def snapshot_name(self, moment: datetime) -> str:
        return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")

    def make_snapshot(
        self,
        parent: Path,
        name: str,
        *,
        complete: bool = True,
        keep: bool = False,
        partial: bool = False,
        in_progress: bool = False,
    ) -> Path:
        directory = parent / name
        directory.mkdir(parents=True, exist_ok=True)
        if complete:
            (directory / "pgdata.tar.gz").write_text("old-archive\n", encoding="utf-8")
        if keep:
            (directory / ".keep").write_text("manual\n", encoding="utf-8")
        if partial:
            (directory / "pgdata.tar.gz.partial").write_text("partial\n", encoding="utf-8")
        if in_progress:
            (directory / ".in-progress").write_text("", encoding="utf-8")
        return directory

    def new_snapshot_dirs(self, parent: Path, known: set[str]) -> list[Path]:
        if not parent.exists():
            return []
        return sorted(
            path
            for path in parent.iterdir()
            if path.is_dir()
            and path.name not in known
            and path.name != "restore-diagnostics"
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

        snapshot_index = self.find_index(
            calls, "--entrypoint tar postgres -czf - -C /var/lib/postgresql/data ."
        )
        snapshot_call = calls[snapshot_index]
        assert "--user postgres" in snapshot_call
        assert " -T " in f" {snapshot_call} "
        assert ":/snapshot" not in snapshot_call
        verify_index = self.find_index(calls, "--entrypoint tar postgres -tzf -")
        restore_index = self.find_index(calls, " --type=")
        assert first_stop < snapshot_index < verify_index < restore_index
        archives = list((root / "restore-snapshots").glob("*/pgdata.tar.gz"))
        assert len(archives) == 1
        assert archives[0].read_text(encoding="utf-8") == "stub-pgdata-archive\n"
        assert archives[0].stat().st_mode & 0o777 == 0o600
        assert archives[0].parent.stat().st_mode & 0o777 == 0o700
        assert not list((root / "restore-snapshots").glob("*/*.partial"))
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
        snapshot_index = self.find_index(
            calls, "--entrypoint tar postgres -czf - -C /var/lib/postgresql/data ."
        )
        restore_index = self.find_index(calls, " --type=")
        rollback_extract = "tar -xzf - -C /var/lib/postgresql/data"
        rollback_pgdata_index = self.find_index(calls, rollback_extract)
        assert snapshot_index < restore_index < rollback_pgdata_index
        verify_indices = [
            index
            for index, call in enumerate(calls)
            if "--entrypoint tar postgres -tzf -" in call
        ]
        assert len(verify_indices) >= 2, "snapshot and rollback must verify the archive"
        rollback_verify_index = verify_indices[-1]
        assert snapshot_index < verify_indices[0] < restore_index
        assert restore_index < rollback_verify_index < rollback_pgdata_index
        assert "find /var/lib/postgresql/data" in calls[rollback_pgdata_index]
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
        assert any("tar -xzf - -C /var/lib/postgresql/data" in call for call in calls)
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
        assert any("tar -xzf - -C /var/lib/postgresql/data" in call for call in calls)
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
        rollback_pgdata = self.find_index(calls, "tar -xzf - -C /var/lib/postgresql/data")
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

    def test_dry_run_prints_pgdata_snapshot_redirect_and_verification_order(
        self, tmp_path
    ) -> None:
        root, log, _state, env = self.make_sandbox(tmp_path)
        result = self.run_restore(
            root,
            env,
            "--dry-run",
            "--target-time",
            "2026-12-19 08:30:00+00",
        )
        assert result.returncode == 0, result.stderr
        assert self.docker_calls(log) == []
        output = result.stdout
        assert "install -d -m 0700" in output
        snapshot = output.index("--entrypoint tar postgres -czf - -C /var/lib/postgresql/data .")
        assert "pgdata.tar.gz.partial" in output[snapshot:]
        verify = output.index("--entrypoint tar postgres -tzf - < ")
        move = output.index("mv ", verify)
        restore = output.index("--type=time")
        assert snapshot < verify < move < restore
        assert "--user postgres" in output[snapshot:verify]
        assert "pgdata.tar.gz.partial" in output[move:restore]

    def test_snapshot_failure_leaves_no_partial_archive_and_restarts_stack(
        self, tmp_path
    ) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-pgdata-snapshot").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(root, env)
        assert result.returncode != 0
        assert "pgdata snapshot failed" in result.stderr
        snapshot_root = root / "restore-snapshots"
        assert not list(snapshot_root.glob("*/pgdata.tar.gz"))
        assert not list(snapshot_root.glob("*/*.partial"))
        calls = self.docker_calls(log)
        assert any(" up -d --no-build" in call for call in calls)
        assert not any(" --type=" in call for call in calls)

    def test_snapshot_verification_failure_discards_archive_and_restarts_stack(
        self, tmp_path
    ) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-pgdata-verify").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(root, env)
        assert result.returncode != 0
        assert "pgdata snapshot" in result.stderr
        assert "verification failed" in result.stderr
        snapshot_root = root / "restore-snapshots"
        assert not list(snapshot_root.glob("*/pgdata.tar.gz"))
        assert not list(snapshot_root.glob("*/*.partial"))
        calls = self.docker_calls(log)
        assert any(" up -d --no-build" in call for call in calls)
        assert not any(" --type=" in call for call in calls)

    def test_rollback_verifies_corrupt_snapshot_before_deleting_pgdata(
        self, tmp_path
    ) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-restore").write_text("fail\n", encoding="utf-8")
        (state / "fail-rollback-verify").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(root, env)
        assert result.returncode != 0
        assert "rolling back" in result.stderr
        assert "failed readability verification" in result.stderr
        assert "pgdata" in result.stderr
        calls = self.docker_calls(log)
        restore_index = self.find_index(calls, " --type=")
        assert not any("find /var/lib/postgresql/data" in call for call in calls), (
            "rollback must not delete pgdata before the archive is verified"
        )
        assert not any("tar -xzf - -C /var/lib/postgresql/data" in call for call in calls)
        assert not any(" up -d" in call for call in calls[restore_index:])
        diagnostics = list(
            (root / "restore-snapshots/restore-diagnostics").glob("*/context.txt")
        )
        assert diagnostics, "rollback failure must preserve diagnostics"

    def test_rollback_aborts_without_deleting_when_snapshot_is_missing(
        self, tmp_path
    ) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "fail-restore").write_text("fail\n", encoding="utf-8")
        snapshot_dir = tmp_path / "explicit-snapshot"
        archive = snapshot_dir / "pgdata.tar.gz"
        result = self.run_restore(
            root,
            env,
            extra_env={
                "SNAPSHOT_DIR": str(snapshot_dir),
                "STUB_REMOVE_SNAPSHOT": str(archive),
            },
        )
        assert result.returncode != 0
        assert "missing or unreadable" in result.stderr
        assert "pgdata" in result.stderr
        calls = self.docker_calls(log)
        verify_indices = [
            index
            for index, call in enumerate(calls)
            if "--entrypoint tar postgres -tzf -" in call
        ]
        restore_index = self.find_index(calls, " --type=")
        assert all(index < restore_index for index in verify_indices)
        assert not any("find /var/lib/postgresql/data" in call for call in calls)
        assert not any("tar -xzf - -C /var/lib/postgresql/data" in call for call in calls)

    def test_restore_tightens_snapshot_directory_permissions(self, tmp_path) -> None:
        root, _log, _state, env = self.make_sandbox(tmp_path)
        snapshot_dir = tmp_path / "shared-snapshot"
        snapshot_dir.mkdir(mode=0o755)
        snapshot_dir.chmod(0o755)
        result = self.run_restore(root, env, extra_env={"SNAPSHOT_DIR": str(snapshot_dir)})
        assert result.returncode == 0, result.stderr
        assert snapshot_dir.stat().st_mode & 0o777 == 0o700
        archive = snapshot_dir / "pgdata.tar.gz"
        assert archive.exists()
        assert archive.stat().st_mode & 0o777 == 0o600

    def test_successful_restore_prunes_expired_snapshots_and_keeps_protected_ones(
        self, tmp_path
    ) -> None:
        root, _log, _state, env = self.make_sandbox(tmp_path)
        parent = root / "restore-snapshots"
        old_newest_protected = self.make_snapshot(
            parent, "20200103T000000Z", keep=True
        )
        old_partial = self.make_snapshot(parent, "20200104T000000Z", partial=True)
        old_in_progress = self.make_snapshot(
            parent, "20200105T000000Z", in_progress=True
        )
        old_incomplete = self.make_snapshot(
            parent, "20200106T000000Z", complete=False
        )
        recent = self.make_snapshot(
            parent, self.snapshot_name(datetime.now(UTC) - timedelta(days=5))
        )
        old_second = self.make_snapshot(parent, "20200102T000000Z")
        old_first = self.make_snapshot(parent, "20200101T000000Z")
        known = {
            path.name
            for path in (
                old_newest_protected,
                old_partial,
                old_in_progress,
                old_incomplete,
                recent,
                old_second,
                old_first,
            )
        }

        result = self.run_restore(
            root,
            env,
            extra_env={
                "SNAPSHOT_RETENTION_COUNT": "1",
                "SNAPSHOT_RETENTION_DAYS": "30",
            },
        )
        assert result.returncode == 0, result.stderr
        assert not old_first.exists()
        assert not old_second.exists()
        for retained in (
            old_newest_protected,
            old_partial,
            old_in_progress,
            old_incomplete,
            recent,
        ):
            assert retained.exists(), f"retention must keep {retained}"
        assert str(old_first) in result.stdout
        assert "removed snapshot" in result.stdout
        assert result.stdout.index("restore complete") > result.stdout.index("removed snapshot")

        current_dirs = self.new_snapshot_dirs(parent, known)
        assert len(current_dirs) == 1
        current = current_dirs[0]
        assert (current / "pgdata.tar.gz").is_file()
        assert not (current / ".in-progress").exists()
        assert not (current / ".keep").exists()

    def test_retention_keeps_recent_snapshots_beyond_the_count(self, tmp_path) -> None:
        root, _log, _state, env = self.make_sandbox(tmp_path)
        parent = root / "restore-snapshots"
        now = datetime.now(UTC)
        newest = self.make_snapshot(parent, self.snapshot_name(now - timedelta(days=5)))
        recent = self.make_snapshot(parent, self.snapshot_name(now - timedelta(days=10)))
        expired = self.make_snapshot(parent, self.snapshot_name(now - timedelta(days=40)))

        result = self.run_restore(
            root,
            env,
            extra_env={
                "SNAPSHOT_RETENTION_COUNT": "1",
                "SNAPSHOT_RETENTION_DAYS": "30",
            },
        )
        assert result.returncode == 0, result.stderr
        assert newest.is_dir()
        assert recent.is_dir()
        assert not expired.exists()

    def test_rollback_preserves_current_snapshot_and_does_not_prune_old_snapshots(
        self, tmp_path
    ) -> None:
        root, _log, state, env = self.make_sandbox(tmp_path)
        parent = root / "restore-snapshots"
        old = self.make_snapshot(parent, "20200101T000000Z")
        (state / "fail-restore").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(
            root,
            env,
            extra_env={
                "SNAPSHOT_RETENTION_COUNT": "0",
                "SNAPSHOT_RETENTION_DAYS": "0",
            },
        )
        assert result.returncode != 0
        assert old.is_dir(), "failed restore must not prune older snapshots"
        current_dirs = self.new_snapshot_dirs(parent, {old.name})
        assert len(current_dirs) == 1
        failed_snapshot = current_dirs[0]
        assert (failed_snapshot / "pgdata.tar.gz").is_file()
        assert (failed_snapshot / ".keep").is_file()
        assert not (failed_snapshot / ".in-progress").exists()
        assert "removed snapshot" not in result.stdout

        (state / "fail-restore").unlink()
        second_snapshot = parent / "20300101T000000Z"
        second = self.run_restore(
            root,
            env,
            extra_env={
                "SNAPSHOT_RETENTION_COUNT": "0",
                "SNAPSHOT_RETENTION_DAYS": "0",
                "SNAPSHOT_DIR": str(second_snapshot),
            },
        )
        assert second.returncode == 0, second.stderr
        assert not old.exists()
        assert failed_snapshot.is_dir(), "rollback snapshot marked keep must survive pruning"
        assert (failed_snapshot / ".keep").is_file()
        assert second_snapshot.is_dir()
        assert (second_snapshot / "pgdata.tar.gz").is_file()

    def test_pgdata_snapshot_failure_marks_failed_snapshot_keep_and_skips_prune(
        self, tmp_path
    ) -> None:
        root, _log, state, env = self.make_sandbox(tmp_path)
        parent = root / "restore-snapshots"
        old = self.make_snapshot(parent, "20200101T000000Z")
        (state / "fail-pgdata-snapshot").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(
            root,
            env,
            extra_env={
                "SNAPSHOT_RETENTION_COUNT": "0",
                "SNAPSHOT_RETENTION_DAYS": "0",
            },
        )
        assert result.returncode != 0
        assert old.is_dir()
        failed_dirs = self.new_snapshot_dirs(parent, {old.name})
        assert len(failed_dirs) == 1
        failed_snapshot = failed_dirs[0]
        assert (failed_snapshot / ".keep").is_file()
        assert not (failed_snapshot / ".in-progress").exists()
        assert not (failed_snapshot / "pgdata.tar.gz").exists()
        assert not list(failed_snapshot.glob("*.partial"))
        assert "removed snapshot" not in result.stdout

    def test_redis_snapshot_failure_preserves_scene_and_skips_prune(self, tmp_path) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        parent = root / "restore-snapshots"
        old = self.make_snapshot(parent, "20200101T000000Z")
        (state / "fail-redis-snapshot").write_text("fail\n", encoding="utf-8")
        result = self.run_restore(
            root,
            env,
            extra_env={
                "SNAPSHOT_RETENTION_COUNT": "0",
                "SNAPSHOT_RETENTION_DAYS": "0",
            },
        )
        assert result.returncode != 0
        assert "failed to snapshot redis" in result.stderr
        assert old.is_dir()
        failed_dirs = self.new_snapshot_dirs(parent, {old.name})
        assert len(failed_dirs) == 1
        failed_snapshot = failed_dirs[0]
        assert (failed_snapshot / "pgdata.tar.gz").is_file()
        assert (failed_snapshot / ".keep").is_file()
        assert not (failed_snapshot / ".in-progress").exists()
        assert not any(" --type=" in call for call in self.docker_calls(log))
        assert "removed snapshot" not in result.stdout

    def test_repeated_restores_prune_previous_snapshots_and_protect_current(
        self, tmp_path
    ) -> None:
        root, _log, _state, env = self.make_sandbox(tmp_path)
        parent = root / "restore-snapshots"
        old = self.make_snapshot(parent, "20000101T000000Z")
        first_snapshot = parent / "20010101T000000Z"
        second_snapshot = parent / "20010102T000000Z"
        retention = {
            "SNAPSHOT_RETENTION_COUNT": "0",
            "SNAPSHOT_RETENTION_DAYS": "0",
        }
        first = self.run_restore(
            root,
            env,
            extra_env={**retention, "SNAPSHOT_DIR": str(first_snapshot)},
        )
        assert first.returncode == 0, first.stderr
        assert not old.exists()
        assert first_snapshot.is_dir()

        second = self.run_restore(
            root,
            env,
            extra_env={**retention, "SNAPSHOT_DIR": str(second_snapshot)},
        )
        assert second.returncode == 0, second.stderr
        assert not first_snapshot.exists()
        assert second_snapshot.is_dir()
        assert (second_snapshot / "pgdata.tar.gz").is_file()

    def test_dry_run_prints_snapshot_retention_cleanup_after_verification(
        self, tmp_path
    ) -> None:
        root, log, _state, env = self.make_sandbox(tmp_path)
        parent = root / "restore-snapshots"
        old = self.make_snapshot(parent, "20200101T000000Z")
        result = self.run_restore(
            root,
            env,
            "--dry-run",
            "--target-time",
            "2026-12-19 08:30:00+00",
            extra_env={
                "SNAPSHOT_RETENTION_COUNT": "1",
                "SNAPSHOT_RETENTION_DAYS": "30",
            },
        )
        assert result.returncode == 0, result.stderr
        assert self.docker_calls(log) == []
        assert old.is_dir()
        output = result.stdout
        assert "prune_snapshots.py prune" in output
        assert "--snapshot-parent" in output
        assert "--keep-dir" in output
        assert "--retention-count 1" in output
        assert "--retention-days 30" in output
        assert "check snapshot disk space" in output
        prune = output.index("prune_snapshots.py prune")
        assert prune > output.index("healthcheck.py")
        assert len(self.new_snapshot_dirs(parent, {old.name})) == 0

    def test_restore_reports_insufficient_disk_space_before_stopping(
        self, tmp_path
    ) -> None:
        root, log, state, env = self.make_sandbox(tmp_path)
        (state / "df-available-kb").write_text("1024\n", encoding="utf-8")
        result = self.run_restore(root, env)
        assert result.returncode != 0
        assert "insufficient disk space for restore snapshot" in result.stderr
        assert "SNAPSHOT_MIN_FREE_MB" in result.stderr
        assert "1 MB available" in result.stderr
        assert not any(" stop " in call for call in self.docker_calls(log))
        assert not any(" --type=" in call for call in self.docker_calls(log))
        assert not (root / "restore-snapshots").exists()

    def test_restore_rejects_invalid_snapshot_retention_config_before_stopping(
        self, tmp_path
    ) -> None:
        root, log, _state, env = self.make_sandbox(tmp_path)
        cases = (
            ("SNAPSHOT_RETENTION_COUNT", "abc", "SNAPSHOT_RETENTION_COUNT"),
            ("SNAPSHOT_RETENTION_DAYS", "-1", "SNAPSHOT_RETENTION_DAYS"),
            ("SNAPSHOT_MIN_FREE_MB", "1.5", "SNAPSHOT_MIN_FREE_MB"),
            ("SNAPSHOT_PARENT", "/", "SNAPSHOT_PARENT"),
        )
        for key, value, label in cases:
            result = self.run_restore(root, env, extra_env={key: value})
            assert result.returncode != 0, (key, value)
            assert f"invalid {label}" in result.stderr, (key, result.stderr)
            assert not any(" stop " in call for call in self.docker_calls(log)), key

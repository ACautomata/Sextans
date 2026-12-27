from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from backup.prune_snapshots import SnapshotRetentionError, SnapshotRetentionPolicy

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "deploy/backup/prune_snapshots.py"


class TestSnapshotRetentionPolicy:
    def test_policy_defaults_keep_newest_count_or_recent_days(self) -> None:
        policy = SnapshotRetentionPolicy()
        assert policy.keep_count == 3
        assert policy.keep_days == 30
        assert policy.should_retain(rank=0, age=timedelta(days=400))
        assert policy.should_retain(rank=2, age=timedelta(days=400))
        assert policy.should_retain(rank=10, age=timedelta(days=29))
        assert not policy.should_retain(rank=3, age=timedelta(days=30))
        assert not policy.should_retain(rank=10, age=timedelta(days=31))

    def test_policy_rejects_negative_or_non_integer_values(self) -> None:
        with pytest.raises(SnapshotRetentionError, match="retention count"):
            SnapshotRetentionPolicy(keep_count=-1)
        with pytest.raises(SnapshotRetentionError, match="retention days"):
            SnapshotRetentionPolicy(keep_days=-1)
        with pytest.raises(SnapshotRetentionError, match="retention count"):
            SnapshotRetentionPolicy(keep_count=True)  # type: ignore[arg-type]


class TestSnapshotPruneCommand:
    def format_name(self, moment: datetime) -> str:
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
        archive_bytes: int = 16,
    ) -> Path:
        directory = parent / name
        directory.mkdir(parents=True)
        if complete:
            (directory / "pgdata.tar.gz").write_bytes(b"x" * archive_bytes)
        if keep:
            (directory / ".keep").write_text("manual\n", encoding="utf-8")
        if partial:
            (directory / "pgdata.tar.gz.partial").write_text("partial\n", encoding="utf-8")
        if in_progress:
            (directory / ".in-progress").write_text("", encoding="utf-8")
        return directory

    def run_prune(
        self,
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "prune", *args],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **(env or {})},
        )

    def test_dry_run_reports_snapshots_without_deleting(self, tmp_path: Path) -> None:
        parent = tmp_path / "restore-snapshots"
        old = self.make_snapshot(parent, "20200101T000000Z")
        result = self.run_prune(
            "--snapshot-parent",
            str(parent),
            "--retention-count",
            "0",
            "--retention-days",
            "0",
            "--dry-run",
        )
        assert result.returncode == 0, result.stderr
        assert f"would remove snapshot {old}" in result.stdout
        assert old.is_dir()

    def test_prune_removes_only_expired_snapshots_inside_root(self, tmp_path: Path) -> None:
        parent = tmp_path / "restore-snapshots"
        old = self.make_snapshot(parent, "20200101T000000Z")
        kept_marker = self.make_snapshot(parent, "20200102T000000Z", keep=True)
        partial = self.make_snapshot(parent, "20200103T000000Z", partial=True)
        in_progress = self.make_snapshot(parent, "20200104T000000Z", in_progress=True)
        incomplete = self.make_snapshot(parent, "20200105T000000Z", complete=False)
        empty_archive = self.make_snapshot(
            parent, "20200106T000000Z", archive_bytes=0
        )
        current = self.make_snapshot(parent, "20200107T000000Z")
        other_dir = parent / "restore-diagnostics"
        other_dir.mkdir()
        (other_dir / "context.txt").write_text("keep\n", encoding="utf-8")
        invalid_name = self.make_snapshot(parent, "20201340T250000Z")
        file_entry = parent / "20200108T000000Z"
        file_entry.write_text("not a directory\n", encoding="utf-8")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep\n", encoding="utf-8")
        symlink = parent / "20200109T000000Z"
        symlink.symlink_to(outside, target_is_directory=True)

        result = self.run_prune(
            "--snapshot-parent",
            str(parent),
            "--keep-dir",
            str(current),
            "--retention-count",
            "0",
            "--retention-days",
            "0",
        )
        assert result.returncode == 0, result.stderr
        assert f"removed snapshot {old}" in result.stdout
        assert not old.exists()
        for retained in (
            kept_marker,
            partial,
            in_progress,
            incomplete,
            empty_archive,
            current,
            other_dir,
            invalid_name,
            symlink,
        ):
            assert retained.exists(), f"prune must retain {retained}"
        assert file_entry.exists()
        assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep\n"
        assert symlink.is_symlink()

    def test_retention_keeps_newest_count_and_recent_days(self, tmp_path: Path) -> None:
        parent = tmp_path / "restore-snapshots"
        now = datetime.now(UTC)
        newest = self.make_snapshot(parent, self.format_name(now - timedelta(days=5)))
        recent = self.make_snapshot(parent, self.format_name(now - timedelta(days=10)))
        old_recentish = self.make_snapshot(parent, self.format_name(now - timedelta(days=40)))
        oldest = self.make_snapshot(parent, self.format_name(now - timedelta(days=50)))

        result = self.run_prune(
            "--snapshot-parent",
            str(parent),
            "--retention-count",
            "1",
            "--retention-days",
            "30",
        )
        assert result.returncode == 0, result.stderr
        assert newest.is_dir() and recent.is_dir()
        assert not old_recentish.exists()
        assert not oldest.exists()

    def test_rejects_empty_root_and_filesystem_root_without_deleting(
        self, tmp_path: Path
    ) -> None:
        decoy = self.make_snapshot(tmp_path, "20200101T000000Z")
        for parent in ("", "   ", "/"):
            result = self.run_prune(
                "--snapshot-parent",
                parent,
                "--retention-count",
                "0",
                "--retention-days",
                "0",
                cwd=tmp_path,
            )
            assert result.returncode != 0, parent
            assert "snapshot retention failed" in result.stderr
        file_parent = tmp_path / "not-a-directory"
        file_parent.write_text("x\n", encoding="utf-8")
        result = self.run_prune(
            "--snapshot-parent",
            str(file_parent),
            "--retention-count",
            "0",
            "--retention-days",
            "0",
        )
        assert result.returncode != 0
        assert "snapshot retention failed" in result.stderr
        assert decoy.is_dir()

    def test_rejects_invalid_retention_values(self, tmp_path: Path) -> None:
        parent = tmp_path / "restore-snapshots"
        parent.mkdir()
        for option, value, label in (
            ("--retention-count", "abc", "retention count"),
            ("--retention-days", "-1", "retention days"),
            ("--retention-count", "-1", "retention count"),
        ):
            result = self.run_prune(
                "--snapshot-parent",
                str(parent),
                option,
                value,
                "--retention-days" if option == "--retention-count" else "--retention-count",
                "0" if option == "--retention-count" else "30",
            )
            assert result.returncode != 0, (option, value)
            assert "snapshot retention failed" in result.stderr
            assert label in result.stderr

    def test_missing_snapshot_parent_is_a_noop(self, tmp_path: Path) -> None:
        parent = tmp_path / "missing-snapshots"
        result = self.run_prune(
            "--snapshot-parent",
            str(parent),
            "--retention-count",
            "1",
            "--retention-days",
            "30",
        )
        assert result.returncode == 0, result.stderr
        assert "snapshot retention: removed 0" in result.stdout
        assert not parent.exists()

    def test_environment_configuration_is_honored(self, tmp_path: Path) -> None:
        parent = tmp_path / "restore-snapshots"
        old = self.make_snapshot(parent, "20200101T000000Z")
        result = self.run_prune(
            env={
                "SNAPSHOT_PARENT": str(parent),
                "SNAPSHOT_RETENTION_COUNT": "0",
                "SNAPSHOT_RETENTION_DAYS": "0",
            }
        )
        assert result.returncode == 0, result.stderr
        assert not old.exists()


class TestSnapshotRetentionDocs:
    def read_docs(self) -> tuple[str, str]:
        readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
        drill = (ROOT / "deploy/backup/restore-drill.md").read_text(encoding="utf-8")
        return readme, drill

    def test_deploy_readme_documents_policy_cleanup_and_disk_requirements(self) -> None:
        readme, _drill = self.read_docs()
        for phrase in (
            "SNAPSHOT_PARENT",
            "SNAPSHOT_RETENTION_COUNT",
            "SNAPSHOT_RETENTION_DAYS",
            "SNAPSHOT_MIN_FREE_MB",
            "prune_snapshots.py",
            ".keep",
            "长期备份",
            "pgBackRest",
            "手工清理",
            "磁盘",
            "不是长期备份",
        ):
            assert phrase in readme, f"deploy/README.md missing: {phrase}"

    def test_restore_drill_documents_retention_cleanup_and_manual_removal(self) -> None:
        readme, drill = self.read_docs()
        assert "SNAPSHOT_RETENTION_COUNT" in readme
        for phrase in (
            "SNAPSHOT_RETENTION_COUNT",
            "SNAPSHOT_RETENTION_DAYS",
            "prune_snapshots.py",
            ".keep",
            "长期备份",
            "restore-diagnostics",
        ):
            assert phrase in drill, f"restore-drill.md missing: {phrase}"

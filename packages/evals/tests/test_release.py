from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sextans.evals.adapter.release import ReleasePublisher


@dataclass
class FakeCompleted:
    returncode: int = 0
    stderr: str = ""


class FakeRunner:
    def __init__(
        self, view_returncode: int = 1, fail_action: str | None = None
    ) -> None:
        self.commands: list[list[str]] = []
        self._view_returncode = view_returncode
        self._fail_action = fail_action

    def __call__(self, command: Any) -> FakeCompleted:
        command_list = list(command)
        self.commands.append(command_list)
        if command_list[1:3] == ["release", "view"]:
            return FakeCompleted(returncode=self._view_returncode)
        if command_list[1:3] == ["release", self._fail_action]:
            return FakeCompleted(returncode=1, stderr="simulated gh failure")
        return FakeCompleted(returncode=0)


class TestRelease:
    def write_reports(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "eval-report.json").write_text("{}", encoding="utf-8")
        (directory / "eval-report.md").write_text("# report\n", encoding="utf-8")

    def test_release_publisher_creates_missing_release_and_uploads_assets(
        self, tmp_path: Path
    ) -> None:
        self.write_reports(tmp_path)
        runner = FakeRunner(view_returncode=1)
        result = ReleasePublisher(runner=runner).publish(
            tmp_path, "evals-20261219", repo="ACautomata/Sextans"
        )
        assert result.created_release is True
        assert [command[1:3] for command in runner.commands] == [
            ["release", "view"],
            ["release", "create"],
            ["release", "upload"],
        ]
        upload = runner.commands[-1]
        assert upload[:3] == ["gh", "release", "upload"]
        assert "evals-20261219" in upload
        assert str(tmp_path / "eval-report.json") in upload
        assert str(tmp_path / "eval-report.md") in upload
        assert "--clobber" in upload
        assert upload[-2:] == ["--repo", "ACautomata/Sextans"]

    def test_release_publisher_reuses_existing_release(self, tmp_path: Path) -> None:
        self.write_reports(tmp_path)
        runner = FakeRunner(view_returncode=0)
        result = ReleasePublisher(runner=runner).publish(tmp_path, "evals-20261219")
        assert result.created_release is False
        assert [command[1:3] for command in runner.commands] == [
            ["release", "view"],
            ["release", "upload"],
        ]

    def test_release_publisher_requires_report_files(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="eval-report.json"):
            ReleasePublisher(runner=FakeRunner()).publish(tmp_path, "evals-empty")

    def test_release_publisher_raises_when_create_release_fails(self, tmp_path: Path) -> None:
        self.write_reports(tmp_path)
        runner = FakeRunner(view_returncode=1, fail_action="create")
        with pytest.raises(RuntimeError, match="release create"):
            ReleasePublisher(runner=runner).publish(tmp_path, "evals-20261219")
        assert [command[1:3] for command in runner.commands] == [
            ["release", "view"],
            ["release", "create"],
        ]

    def test_release_publisher_raises_when_upload_fails(self, tmp_path: Path) -> None:
        self.write_reports(tmp_path)
        runner = FakeRunner(view_returncode=0, fail_action="upload")
        with pytest.raises(RuntimeError, match="release upload"):
            ReleasePublisher(runner=runner).publish(tmp_path, "evals-20261219")

from __future__ import annotations

import pytest
from offline.versioning import Changelog, SemanticVersion, VersionCommand, VersionFile


class TestOfflineVersioning:
    def test_semantic_version_parses_and_orders(self) -> None:
        assert str(SemanticVersion.parse("1.2.3")) == "1.2.3"
        assert SemanticVersion.parse("0.10.0") > SemanticVersion.parse("0.9.0")
        assert SemanticVersion.parse("1.0.0") > SemanticVersion.parse("1.0.0-rc.1")
        assert SemanticVersion.parse("1.0.0-alpha.1") < SemanticVersion.parse("1.0.0-alpha.2")
        assert SemanticVersion.parse("1.0.0-alpha") < SemanticVersion.parse("1.0.0-alpha.1")
        assert SemanticVersion.parse("1.0.0") == SemanticVersion.parse("1.0.0+build.5")

    def test_semantic_version_rejects_invalid_input(self) -> None:
        with pytest.raises(ValueError):
            SemanticVersion.parse("1.2")
        with pytest.raises(ValueError):
            SemanticVersion.parse("v1.2.3")
        with pytest.raises(ValueError):
            SemanticVersion.parse("1.2.3.4")

    def test_version_file_roundtrip(self, tmp_path) -> None:
        path = tmp_path / "VERSION"
        VersionFile(path).write(SemanticVersion.parse("0.2.0"))
        assert path.read_text(encoding="utf-8").strip() == "0.2.0"
        assert VersionFile(path).read() == SemanticVersion.parse("0.2.0")

    def test_version_file_reports_missing_file(self, tmp_path) -> None:
        with pytest.raises(FileNotFoundError):
            VersionFile(tmp_path / "VERSION").read()

    def test_changelog_detects_version_entry(self, tmp_path) -> None:
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text(
            "# Changelog\n\n## [0.2.0] - 2026-12-19\n\n- Added X\n\n## [0.1.0] - 2026-12-01\n",
            encoding="utf-8",
        )
        checker = Changelog(changelog)
        assert checker.has_version(SemanticVersion.parse("0.2.0")) is True
        assert checker.has_version(SemanticVersion.parse("0.3.0")) is False

    def test_version_command_compare_exit_codes(self, tmp_path, capsys) -> None:
        assert VersionCommand(["compare", "0.1.0", "0.2.0"]).run() == 0
        assert VersionCommand(["compare", "0.2.0", "0.2.0"]).run() == 1
        assert VersionCommand(["compare", "0.3.0", "0.2.0"]).run() == 1
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text("## [0.2.0] - 2026-12-19\n", encoding="utf-8")
        assert VersionCommand(["check-changelog", "0.2.0", str(changelog)]).run() == 0
        assert VersionCommand(["check-changelog", "0.3.0", str(changelog)]).run() == 1

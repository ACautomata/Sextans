from __future__ import annotations

import re
from pathlib import Path

from offline.versioning import Changelog, VersionCommand, VersionFile

ROOT = Path(__file__).resolve().parents[3]
CHANGELOG = ROOT / "CHANGELOG.md"
DEPLOY_README = ROOT / "deploy/README.md"
SESSION_MIGRATIONS = ROOT / "services/control-plane/adapter/db/session/migrations"
MARKDOWN_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


class TestUpgradeChangelog:
    def section(self, version: str) -> str:
        text = CHANGELOG.read_text(encoding="utf-8")
        match = re.search(
            rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)",
            text,
            re.MULTILINE | re.DOTALL,
        )
        assert match is not None, f"CHANGELOG missing section for {version}"
        return match.group(1)

    def test_version_file_and_changelog_are_accepted_by_upgrade_check(self) -> None:
        version = VersionFile(ROOT / "VERSION").read()
        assert Changelog(CHANGELOG).has_version(version)
        assert VersionCommand(["check-changelog", str(version), str(CHANGELOG)]).run() == 0

    def test_released_version_records_additive_migrations_0013_to_0015(self) -> None:
        section = self.section("0.2.0")
        for migration in (
            "0013_session_run_claimed_at",
            "0014_handoff_idempotency_scope_to_session",
            "0015_interrupt_resume",
        ):
            assert migration in section, f"0.2.0 CHANGELOG must document {migration}"
            assert (SESSION_MIGRATIONS / f"{migration}.py").is_file()
        assert "upgrade" in section.lower() or "升级" in section

    def test_released_version_documents_manual_compose_and_env_sync(self) -> None:
        section = self.section("0.2.0")
        for token in (
            "TRUSTED_PROXY_CIDRS",
            "docker-compose.yml",
            "deploy/",
            ".env",
        ):
            assert token in section, f"0.2.0 CHANGELOG must document {token}"
        assert any(word in section for word in ("手动", "人工")), (
            "0.2.0 CHANGELOG must state the manual compose/deploy sync step"
        )
        assert "不会自动" not in section, (
            "0.2.0 CHANGELOG must not carry the outdated automatic-sync contradiction"
        )
        assert "自动同步" not in section, (
            "automatic deployment sync belongs in Unreleased, not the released 0.2.0 section"
        )

    def test_release_section_documents_automatic_deploy_sync(self) -> None:
        section = self.section("0.3.2")
        for token in (
            "docker-compose.yml",
            "deploy/",
            ".env",
            "SEXTANS_VERSION",
            "upgrade.sh",
            "rollback.sh",
            "deployment_sync.py",
            "network_topology.py",
            ".sextans-previous-deploy/",
            "manifest.json",
            "TRUSTED_PROXY_CIDRS",
        ):
            assert token in section, f"0.3.2 CHANGELOG must document {token}"
        assert "自动" in section, "0.3.2 must state deployment definitions sync automatically"
        assert "不会自动" not in section, "0.3.2 must not contradict automatic sync"
        assert "一次性更新" in section, (
            "0.3.2 must document the one-time script update for old installations"
        )
        assert "Unreleased" not in self.section("0.3.1").replace("`Unreleased`", "")
        assert "Unreleased" not in self.section("0.3.2").replace("`Unreleased`", "")

    def test_release_section_documents_network_topology_rebuild(self) -> None:
        section = self.section("0.3.2")
        for token in (
            "network_topology.py",
            "WEB_EDGE_IP",
            "COMPOSE_SUBNET",
            "COMPOSE_IP_RANGE",
            "ip_range",
            "check-network-ipam",
            "docker compose up",
            "--remove-orphans",
            "subnet_preflight.py",
            "数据卷",
            "edge",
            "default",
        ):
            assert token in section, f"0.3.2 CHANGELOG must document {token}"
        assert "deploy/upgrade/network_topology.py" in section, (
            "0.3.2 must list network_topology.py in the one-time script update"
        )

    def test_release_section_documents_backup_restore_retention(self) -> None:
        section = self.section("0.3.2")
        for token in (
            "pgBackRest",
            "postgres",
            "backup.sh",
            "restore.sh",
            "SNAPSHOT_PARENT",
            "SNAPSHOT_MIN_FREE_MB",
            "SNAPSHOT_RETENTION_COUNT",
            "SNAPSHOT_RETENTION_DAYS",
            "prune_snapshots.py",
            "restore-drill.md",
        ):
            assert token in section, f"0.3.2 CHANGELOG must document {token}"

    def test_release_changelog_links_resolve(self) -> None:
        section = self.section("0.3.2")
        links = [
            link
            for link in MARKDOWN_LINK.findall(section)
            if not link.startswith(("http://", "https://", "#", "mailto:"))
        ]
        assert links, "0.3.2 CHANGELOG should link to deploy docs"
        for link in links:
            target = ROOT / link.split("#", 1)[0]
            assert target.is_file(), f"CHANGELOG link target does not exist: {link}"

    def test_current_version_section_is_released_and_has_upgrade_note(self) -> None:
        section = self.section("0.3.2")
        assert "Upgrade notes" in section
        assert "数据库迁移" in section
        previous = self.section("0.3.1")
        assert "Upgrade notes" in previous
        assert "无数据库迁移" in previous

    def test_released_version_documents_backup_restore_and_manual_steps(self) -> None:
        section = self.section("0.2.0")
        for token in (
            "pgBackRest",
            "postgres",
            "backup.sh",
            "restore.sh",
            "SNAPSHOT_PARENT",
            "restore-drill.md",
        ):
            assert token in section, f"0.2.0 CHANGELOG must document {token}"

    def test_released_version_changelog_links_resolve(self) -> None:
        section = self.section("0.2.0")
        links = [
            link
            for link in MARKDOWN_LINK.findall(section)
            if not link.startswith(("http://", "https://", "#", "mailto:"))
        ]
        assert links, "0.2.0 CHANGELOG should link to deploy docs"
        for link in links:
            target = ROOT / link.split("#", 1)[0]
            assert target.is_file(), f"CHANGELOG link target does not exist: {link}"

    def test_deploy_readme_local_links_resolve(self) -> None:
        text = DEPLOY_README.read_text(encoding="utf-8")
        links = MARKDOWN_LINK.findall(text)
        for link in links:
            if link.startswith(("http://", "https://", "#", "mailto:")):
                continue
            target = (DEPLOY_README.parent / link.split("#", 1)[0]).resolve()
            assert target.is_file() or target.is_dir(), f"deploy/README.md broken link: {link}"

    def test_deploy_readme_upgrade_section_links_changelog_notes(self) -> None:
        text = DEPLOY_README.read_text(encoding="utf-8")
        assert "../CHANGELOG.md" in text, "deploy/README.md must link to CHANGELOG.md"
        assert "backup/restore-drill.md" in text
        assert "升级注意事项" in text
        assert "deploy/upgrade/upgrade.sh" in text or "./deploy/upgrade/upgrade.sh" in text

    def test_deploy_readme_documents_network_topology_rebuild(self) -> None:
        text = DEPLOY_README.read_text(encoding="utf-8")
        for token in (
            "network_topology.py",
            "network_topology.py compare",
            "check-network-ipam",
            "--remove-orphans",
            "--ignore-project-networks",
            "COMPOSE_IP_RANGE",
            "ip_range",
            "WEB_EDGE_IP",
            "down --remove-orphans",
            "数据卷",
        ):
            assert token in text, f"deploy/README.md must document {token}"
        assert "install -m 644 \"${PKG_DIR}/deploy/upgrade/network_topology.py\"" in text

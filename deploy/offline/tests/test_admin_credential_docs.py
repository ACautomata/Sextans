from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from psycopg.conninfo import conninfo_to_dict
from sextans.common import DatabaseUrl

ROOT = Path(__file__).resolve().parents[3]


class TestAdminCredentialDocs:
    def deploy_readme(self) -> str:
        return (ROOT / "deploy/README.md").read_text(encoding="utf-8")

    def env_example(self) -> str:
        return (ROOT / ".env.example").read_text(encoding="utf-8")

    def test_deploy_readme_drops_the_shell_history_claim_for_exec_env(self) -> None:
        readme = self.deploy_readme()
        assert "避免把密码留在 shell 历史" not in readme
        assert "不能避免 shell 历史" in readme
        for line in readme.splitlines():
            if "exec -e SEXTANS_ADMIN_PASSWORD" in line:
                assert "请勿使用" in line or "不能避免" in line, line
        assert "/proc" in readme
        assert "进程环境" in readme

    def test_deploy_readme_documents_hidden_interactive_and_stdin_input(self) -> None:
        readme = self.deploy_readme()
        for phrase in (
            "--password-stdin",
            "隐藏输入",
            "确认",
            "SEXTANS_ADMIN_PASSWORD",
            "SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE",
        ):
            assert phrase in readme, f"deploy/README.md missing: {phrase}"

    def test_deploy_readme_documents_password_policy_and_sources(self) -> None:
        readme = self.deploy_readme()
        for phrase in (
            "15",
            "Argon2id",
            "NIST SP 800-63B-4",
            "OWASP",
            "泄露口令",
            "PBKDF2",
        ):
            assert phrase in readme, f"deploy/README.md missing: {phrase}"

    def test_deploy_readme_distinguishes_raw_env_values_and_manual_url_encoding(self) -> None:
        readme = self.deploy_readme()
        for phrase in (
            "原始",
            "URL 编码",
            "Sextans-Db_2026~acme",
            "p%40ss%3Aword",
            "A-Z a-z 0-9 - . _ ~",
        ):
            assert phrase in readme, f"deploy/README.md missing: {phrase}"
        env_example = self.env_example()
        assert "原始" in env_example
        assert "A-Z a-z 0-9 - . _ ~" in env_example
        assert "URL 编码" in env_example

    def test_documented_compose_database_password_example_round_trips(self) -> None:
        password = "Sextans-Db_2026~acme"
        url = f"postgresql://agent_runtime:{password}@postgres:5432/sextans"
        for parsed in (
            conninfo_to_dict(url),
            conninfo_to_dict(DatabaseUrl.conninfo(url, "mcp_compound")),
        ):
            assert parsed["user"] == "agent_runtime"
            assert parsed["password"] == password
            assert parsed["host"] == "postgres"
            assert parsed["dbname"] == "sextans"

    def test_documented_manual_url_encoding_example_round_trips(self) -> None:
        url = "postgresql://agent_runtime:p%40ss%3Aword@postgres:5432/sextans"
        for parsed in (
            conninfo_to_dict(url),
            conninfo_to_dict(DatabaseUrl.conninfo(url, "mcp_compound")),
        ):
            assert parsed["password"] == "p@ss:word"
            assert parsed["host"] == "postgres"

    def test_reserved_characters_do_not_round_trip_through_the_raw_compose_url(self) -> None:
        for character in ("@", "/", "?", "#", "%", "[", "]", " "):
            password = f"Sextans-Db{character}2026acme"
            url = f"postgresql://agent_runtime:{password}@postgres:5432/sextans"
            libpq_ok = False
            try:
                parsed = conninfo_to_dict(url)
                libpq_ok = (
                    parsed.get("password") == password
                    and parsed.get("host") == "postgres"
                    and parsed.get("user") == "agent_runtime"
                )
            except Exception:
                libpq_ok = False
            urlparse_ok = False
            try:
                parsed_url = urlparse(url)
                urlparse_ok = (
                    parsed_url.password == password
                    and parsed_url.hostname == "postgres"
                    and parsed_url.username == "agent_runtime"
                )
            except ValueError:
                urlparse_ok = False
            assert not (libpq_ok and urlparse_ok), character

from __future__ import annotations

import glob
from pathlib import Path
from unittest.mock import MagicMock

import psycopg
import pytest
from postgres_harness import DbHandle, PlanningPostgresCluster


class TestPlanningHarnessRoleAndSafety:
    def test_create_raw_database_works_without_prior_template(self) -> None:
        cluster = PlanningPostgresCluster().ensure_started()
        names: list[str] = []
        try:
            assert cluster.template_db is None
            raw_name = cluster.create_raw_database()
            names.append(raw_name)
            assert cluster.template_db is None

            handle = DbHandle(cluster=cluster, name=raw_name)
            cluster.alembic_upgrade_head(raw_name)

            with psycopg.connect(handle.owner_url()) as conn, conn.transaction():
                conn.execute('SET LOCAL ROLE "mcp_planning_read"')
                assert conn.execute("SELECT current_user").fetchone()[0] == "mcp_planning_read"
            with psycopg.connect(handle.role_dsn("mcp_numerics")) as conn:
                assert conn.execute("SELECT current_user").fetchone()[0] == "mcp_numerics"

            db_from_template = cluster.create_database()
            names.append(db_from_template)
            second_raw = cluster.create_raw_database()
            names.append(second_raw)
            with psycopg.connect(DbHandle(cluster, second_raw).owner_url()) as conn:
                assert conn.execute("SELECT current_user").fetchone()[0] == "mcp_planning"
            cluster.drop_database(db_from_template)
            cluster.drop_database(second_raw)
            names.clear()
        finally:
            for name in names:
                cluster.drop_database(name)
            cluster.stop()

    def test_ensure_started_never_uses_external_pg_even_with_postgres_host_and_ci(
        self, monkeypatch
    ) -> None:
        cluster = PlanningPostgresCluster()
        monkeypatch.setattr(cluster, "_binary", lambda name: None)
        monkeypatch.setenv("POSTGRES_HOST", "192.0.2.123")
        monkeypatch.setenv("POSTGRES_PORT", "5432")
        monkeypatch.setenv("CI", "true")

        real_connect = psycopg.connect
        contacted: list[str] = []

        def tracking_connect(conninfo="", *args, **kwargs):
            if "192.0.2.123" in str(conninfo):
                contacted.append(str(conninfo))
                return MagicMock()
            return real_connect(conninfo, *args, **kwargs)

        monkeypatch.setattr("postgres_harness.psycopg.connect", tracking_connect)
        with pytest.raises(pytest.skip.Exception):
            cluster.ensure_started()

        assert contacted == []
        assert cluster.external is False
        assert cluster.started is False

    def test_external_instance_never_connects_for_role_or_password_mutations(
        self, monkeypatch
    ) -> None:
        cluster = PlanningPostgresCluster()
        cluster.external = True
        cluster.host = "192.0.2.123"
        cluster.port = 5432

        def forbidden_connect(conninfo="", *args, **kwargs):
            raise AssertionError(f"external host contacted: {conninfo}")

        monkeypatch.setattr("postgres_harness.psycopg.connect", forbidden_connect)
        with pytest.raises(RuntimeError):
            cluster.ensure_template()
        with pytest.raises(RuntimeError):
            cluster.create_raw_database()

    def test_binary_finds_debian_ubuntu_postgresql_layout(self, monkeypatch) -> None:
        cluster = PlanningPostgresCluster()
        real_glob = glob.glob
        real_is_file = Path.is_file

        def fake_which(name: str):
            return None

        def fake_glob(pattern: str, **kwargs):
            if pattern == "/usr/lib/postgresql/*/bin/initdb":
                return ["/usr/lib/postgresql/16/bin/initdb"]
            return real_glob(pattern, **kwargs)

        def fake_is_file(path: Path) -> bool:
            if str(path) == "/usr/lib/postgresql/16/bin/initdb":
                return True
            if str(path).startswith(("/opt/homebrew", "/usr/local")):
                return False
            return real_is_file(path)

        monkeypatch.setattr("postgres_harness.shutil.which", fake_which)
        monkeypatch.setattr("glob.glob", fake_glob)
        monkeypatch.setattr("pathlib.Path.is_file", fake_is_file)

        assert cluster._binary("initdb") == "/usr/lib/postgresql/16/bin/initdb"

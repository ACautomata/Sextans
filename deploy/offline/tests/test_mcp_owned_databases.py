"""Behavioral checks for per-MCP owned databases and roles on a fresh cluster."""

from __future__ import annotations

import glob
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[3]
INITDB_DIR = ROOT / "deploy/compose/initdb"

# service -> (login role, owned database)
MCP_OWNERSHIP = {
    "compound-library": ("mcp_compound", "sextans_mcp_compound"),
    "molecule-properties": ("mcp_properties", "sextans_mcp_properties"),
    "knowledge": ("mcp_knowledge", "sextans_mcp_knowledge"),
    "formulation-rules": ("mcp_formulation", "sextans_mcp_formulation"),
    "experiment-templates": ("mcp_templates", "sextans_mcp_templates"),
    "numerics": ("mcp_numerics", "sextans_mcp_numerics"),
    "planning": ("mcp_planning", "sextans_mcp_planning"),
}
MCP_TABLES = {
    "compound-library": "compound",
    "molecule-properties": "publication",
    "knowledge": "corpus",
    "formulation-rules": "formulation",
    "experiment-templates": "template",
    "numerics": "numerical_run",
    "planning": "report_submission",
}
SHARED_DATABASE = "sextans"
SHARED_SCHEMAS = {"identity", "session", "runtime_checkpoint", "runtime_memory"}
SYSTEM_SCHEMAS = {"public", "information_schema", "pg_catalog", "pg_toast"}


class PostgresCluster:
    """Disposable private PostgreSQL cluster started from local server binaries."""

    def __init__(self) -> None:
        self.tmp_dir: str | None = None
        self.port = 0
        self.started = False

    def _binary(self, name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        patterns = (
            f"/opt/homebrew/opt/postgresql@*/bin/{name}",
            f"/usr/lib/postgresql/*/bin/{name}",
            f"/usr/local/opt/postgresql@*/bin/{name}",
        )
        for pattern in patterns:
            for candidate in sorted(glob.glob(pattern), reverse=True):
                if Path(candidate).is_file():
                    return candidate
        return None

    def _free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def start(self) -> None:
        initdb = self._binary("initdb")
        pg_ctl = self._binary("pg_ctl")
        if not initdb or not pg_ctl:
            pytest.skip("PostgreSQL server binaries unavailable")
        tmp_dir = tempfile.mkdtemp(prefix="sextans-mcp-db-")
        self.tmp_dir = tmp_dir
        data_dir = str(Path(tmp_dir) / "data")
        self.port = self._free_port()
        subprocess.run(
            [initdb, "-D", data_dir, "-U", "postgres", "--auth=trust", "--no-locale", "-E", "UTF8"],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        subprocess.run(
            [
                pg_ctl,
                "-D",
                data_dir,
                "-o",
                f"-p {self.port} -k {tmp_dir} -c listen_addresses=127.0.0.1",
                "-l",
                str(Path(tmp_dir) / "postgres.log"),
                "start",
                "-w",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.started = True

    def stop(self) -> None:
        if self.started and self.tmp_dir:
            pg_ctl = self._binary("pg_ctl")
            if pg_ctl:
                subprocess.run(
                    [pg_ctl, "-D", str(Path(self.tmp_dir) / "data"), "stop", "-m", "immediate"],
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self.started = False

    def dsn(self, dbname: str, user: str = "postgres") -> str:
        return f"host=127.0.0.1 port={self.port} dbname={dbname} user={user}"

    def psql(
        self, filename: str, *, database: str = SHARED_DATABASE
    ) -> subprocess.CompletedProcess:
        psql = self._binary("psql")
        assert psql is not None
        env = {**os.environ}
        env.setdefault("PGPASSWORD", "")
        return subprocess.run(
            [
                psql,
                "-h",
                "127.0.0.1",
                "-p",
                str(self.port),
                "-U",
                "postgres",
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
                "-f",
                str(INITDB_DIR / filename),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def create_database(self, name: str) -> None:
        with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{name}"')


@dataclass(frozen=True)
class ProvisionedCluster:
    cluster: PostgresCluster

    def query(self, database: str, sql: str, params: tuple | None = None) -> list[tuple]:
        with psycopg.connect(self.cluster.dsn(database)) as conn:
            if params is None:
                return conn.execute(sql).fetchall()
            return conn.execute(sql, params).fetchall()


class FreshClusterProvisioner:
    """Runs the fresh-install SQL and the idempotent upgrade SQL on a new cluster."""

    def provision(self) -> ProvisionedCluster:
        cluster = PostgresCluster()
        cluster.start()
        try:
            cluster.create_database(SHARED_DATABASE)
            for filename in ("01-schemas.sql", "04-mcp-databases.sql"):
                completed = cluster.psql(filename)
                assert completed.returncode == 0, completed.stderr
            repeated = cluster.psql("04-mcp-databases.sql")
            assert repeated.returncode == 0, repeated.stderr
            return ProvisionedCluster(cluster)
        except BaseException:
            cluster.stop()
            raise


class TestMcpOwnedDatabases:
    @pytest.fixture(scope="module")
    @classmethod
    def provisioned_cluster(cls) -> Iterator[ProvisionedCluster]:
        provisioned = FreshClusterProvisioner().provision()
        try:
            yield provisioned
        finally:
            provisioned.cluster.stop()

    def test_shared_sextans_database_has_only_control_plane_and_runtime_schemas(
        self, provisioned_cluster: ProvisionedCluster
    ) -> None:
        schemas = {
            row[0]
            for row in provisioned_cluster.query(
                SHARED_DATABASE,
                "SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg_%'"
                " AND nspname <> 'information_schema'",
            )
        }
        assert schemas == SHARED_SCHEMAS | {"public"}

        mcp_owned_objects = provisioned_cluster.query(
            SHARED_DATABASE,
            "SELECT count(*) FROM pg_class c"
            " JOIN pg_roles r ON r.oid = c.relowner"
            " WHERE r.rolname LIKE 'mcp_%'",
        )[0][0]
        assert mcp_owned_objects == 0

        mcp_schema_members = provisioned_cluster.query(
            SHARED_DATABASE,
            "SELECT count(*) FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner"
            " WHERE r.rolname LIKE 'mcp_%'",
        )[0][0]
        assert mcp_schema_members == 0

    def test_each_mcp_role_owns_and_can_only_connect_to_its_own_database(
        self, provisioned_cluster: ProvisionedCluster
    ) -> None:
        cluster = provisioned_cluster.cluster
        for service, (role, database) in MCP_OWNERSHIP.items():
            owner = provisioned_cluster.query(
                "postgres",
                "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s",
                (database,),
            )
            assert owner == [(role,)], service

            allowed = provisioned_cluster.query(
                "postgres", "SELECT has_database_privilege(%s, %s, 'CONNECT')", (role, database)
            )[0][0]
            assert allowed is True, service

            foreign_databases = [
                SHARED_DATABASE,
                *(name for _, name in MCP_OWNERSHIP.values() if name != database),
            ]
            for foreign in foreign_databases:
                denied = provisioned_cluster.query(
                    "postgres", "SELECT has_database_privilege(%s, %s, 'CONNECT')", (role, foreign)
                )[0][0]
                assert denied is False, (service, foreign)

            for shared_role in ("control_plane", "agent_runtime"):
                shared_access = provisioned_cluster.query(
                    "postgres",
                    "SELECT has_database_privilege(%s, %s, 'CONNECT')",
                    (shared_role, database),
                )[0][0]
                assert shared_access is False, (service, shared_role)

            psql = cluster._binary("psql")
            assert psql is not None
            own = subprocess.run(
                [
                    psql,
                    "-h",
                    "127.0.0.1",
                    "-p",
                    str(cluster.port),
                    "-U",
                    role,
                    "-d",
                    database,
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    "CREATE TABLE WORK_TABLE_OK (id int); DROP TABLE WORK_TABLE_OK;",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert own.returncode == 0, (service, own.stderr)

            foreign = subprocess.run(
                [
                    psql,
                    "-h",
                    "127.0.0.1",
                    "-p",
                    str(cluster.port),
                    "-U",
                    role,
                    "-d",
                    SHARED_DATABASE,
                    "-c",
                    "SELECT 1",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert foreign.returncode != 0, service

    def test_mcp_databases_only_use_the_public_schema(
        self, provisioned_cluster: ProvisionedCluster
    ) -> None:
        for service, (_, database) in MCP_OWNERSHIP.items():
            schemas = {
                row[0]
                for row in provisioned_cluster.query(
                    database,
                    "SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg_%'"
                    " AND nspname <> 'information_schema'",
                )
            }
            assert schemas == {"public"}, service

        extensions = {
            row[0]
            for row in provisioned_cluster.query(
                "sextans_mcp_knowledge", "SELECT extname FROM pg_extension"
            )
        }
        assert "vector" in extensions
        shared_extensions = {
            row[0]
            for row in provisioned_cluster.query(
                SHARED_DATABASE, "SELECT extname FROM pg_extension"
            )
        }
        assert "pg_trgm" in shared_extensions

    def test_migrations_run_as_mcp_roles_and_stay_in_their_own_database(
        self, provisioned_cluster: ProvisionedCluster
    ) -> None:
        cluster = provisioned_cluster.cluster
        for service, (role, database) in MCP_OWNERSHIP.items():
            service_root = ROOT / "services/mcp" / service
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.endswith("_DATABASE_URL")
            }
            env.update(
                {
                    "DATABASE_URL": (
                        f"postgresql://{role}:{role}@127.0.0.1:{cluster.port}/{database}"
                    ),
                    "INTERNAL_JWT_SECRET": "deploy-topology-test-secret-0123456789",
                    "ALLOW_DEV_DEFAULTS": "true",
                }
            )
            result = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=service_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, (service, result.stderr)

            schemas = {
                row[0]
                for row in provisioned_cluster.query(
                    database,
                    "SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg_%'"
                    " AND nspname <> 'information_schema'",
                )
            }
            assert schemas == {"public"}, service
            tables = {
                row[0]
                for row in provisioned_cluster.query(
                    database,
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
                )
            }
            assert {MCP_TABLES[service], "alembic_version"} <= tables, service
            owners = {
                row[0]
                for row in provisioned_cluster.query(
                    database,
                    "SELECT tableowner FROM pg_tables WHERE schemaname = 'public'"
                    " AND tablename = %s",
                    (MCP_TABLES[service],),
                )
            }
            assert owners == {role}, service

        shared_tables = provisioned_cluster.query(
            SHARED_DATABASE,
            "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'",
        )[0][0]
        assert shared_tables == 0
        shared_mcp_objects = provisioned_cluster.query(
            SHARED_DATABASE,
            "SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner"
            " WHERE r.rolname LIKE 'mcp_%'",
        )[0][0]
        assert shared_mcp_objects == 0

    def test_mcp_roles_have_no_access_to_shared_schemas(
        self, provisioned_cluster: ProvisionedCluster
    ) -> None:
        for _, (role, _) in MCP_OWNERSHIP.items():
            for schema in ("identity", "session", "runtime_checkpoint", "runtime_memory"):
                allowed = provisioned_cluster.query(
                    SHARED_DATABASE,
                    "SELECT has_schema_privilege(%s, %s, 'USAGE')",
                    (role, schema),
                )[0][0]
                assert allowed is False, (role, schema)

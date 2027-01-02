"""Private PostgreSQL cluster and planning database provisioning for tests.

The helpers in this module never create or modify roles or databases on a shared
PostgreSQL server (the local 5432 cluster or the CI service container). Each test
process boots its own disposable cluster from local server binaries inside the
system temp directory and talks to it on a random loopback port.
"""

from __future__ import annotations

import atexit
import glob
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import psycopg
import pytest
from psycopg.sql import SQL, Identifier, Literal

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANNING_ROOT = REPO_ROOT / "services" / "mcp" / "planning"
MCP_PLANNING_ROLE = "mcp_planning"


class PrivatePostgresCluster:
    """Disposable private PostgreSQL cluster in the system temp directory."""

    SHARED_PORTS = frozenset({5432, 55432})

    def __init__(self) -> None:
        self.host = "127.0.0.1"
        self.port = 0
        self.user = "postgres"
        self.password = "postgres"
        self.started = False
        self.tmp_dir: str | None = None
        self.pg_ctl: str | None = None

    def binary(self, name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        for pattern in (
            f"/usr/lib/postgresql/*/bin/{name}",
            f"/opt/homebrew/opt/postgresql@*/bin/{name}",
            f"/opt/homebrew/bin/{name}",
            f"/usr/local/opt/postgresql@*/bin/{name}",
            f"/usr/local/bin/{name}",
        ):
            for candidate in sorted(glob.glob(pattern), reverse=True):
                if Path(candidate).is_file():
                    return candidate
        pg_config = shutil.which("pg_config")
        if pg_config:
            out = subprocess.run(
                [pg_config, "--bindir"], capture_output=True, text=True, check=False
            )
            candidate = Path(out.stdout.strip()) / name
            if out.returncode == 0 and candidate.is_file():
                return str(candidate)
        return None

    def free_port(self) -> int:
        while True:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            if port not in self.SHARED_PORTS:
                return port

    def ensure_started(self) -> PrivatePostgresCluster:
        if self.started:
            return self
        initdb = self.binary("initdb")
        pg_ctl = self.binary("pg_ctl")
        if not initdb or not pg_ctl:
            pytest.skip("PostgreSQL server binaries (initdb/pg_ctl) unavailable")
        tmp_dir = tempfile.mkdtemp(prefix="sextans-itest-pg-", dir=tempfile.gettempdir())
        self.tmp_dir = tmp_dir
        data_dir = str(Path(tmp_dir) / "data")
        self.pg_ctl = pg_ctl
        self.port = self.free_port()
        try:
            subprocess.run(
                [
                    initdb,
                    "-D",
                    data_dir,
                    "-U",
                    "postgres",
                    "--auth=trust",
                    "--no-locale",
                    "-E",
                    "UTF8",
                ],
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
                    f"-p {self.port} -k {tmp_dir} -c listen_addresses=127.0.0.1"
                    " -c max_connections=200",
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
        except Exception:
            self.stop()
            raise
        self.started = True
        atexit.register(self.stop)
        return self

    def admin_dsn(self, dbname: str = "postgres") -> str:
        return (
            f"host={self.host} port={self.port} dbname={dbname} "
            f"user={self.user} password={self.password} connect_timeout=10"
        )

    def drop_database(self, name: str) -> None:
        if not self.started:
            return
        try:
            with psycopg.connect(self.admin_dsn(), autocommit=True) as conn:
                conn.execute(
                    SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(Identifier(name))
                )
        except Exception:
            pass

    def stop(self) -> None:
        if self.started and self.tmp_dir and self.pg_ctl:
            subprocess.run(
                [
                    self.pg_ctl,
                    "-D",
                    str(Path(self.tmp_dir) / "data"),
                    "stop",
                    "-m",
                    "immediate",
                    "-w",
                ],
                capture_output=True,
                check=False,
                timeout=30,
            )
            self.started = False
        if self.tmp_dir:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self.tmp_dir = None


class PlanningPostgresEnvironment:
    """Process-wide owner of the private cluster used by planning tests."""

    def __init__(self) -> None:
        self._cluster: PrivatePostgresCluster | None = None

    def cluster(self) -> PrivatePostgresCluster:
        if self._cluster is None:
            self._cluster = PrivatePostgresCluster().ensure_started()
        return self._cluster

    def started(self) -> bool:
        return self._cluster is not None and self._cluster.started

    def stop(self) -> None:
        if self._cluster is not None:
            self._cluster.stop()
            self._cluster = None


planning_postgres = PlanningPostgresEnvironment()


class PlanningTestDatabase:
    """Planning database owned by ``mcp_planning`` inside the private cluster."""

    def __init__(self, name: str, password: str, jwt_secret: str) -> None:
        self.name = name
        self.password = password
        self.jwt_secret = jwt_secret
        self.prepared = False

    def ensure(self) -> PlanningTestDatabase:
        if self.prepared:
            return self
        cluster = planning_postgres.cluster()
        self.provision(cluster)
        self.upgrade_head(cluster)
        self.prepared = True
        return self

    def provision(self, cluster: PrivatePostgresCluster) -> None:
        with psycopg.connect(cluster.admin_dsn(), autocommit=True) as conn:
            conn.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning') THEN
                        CREATE ROLE mcp_planning NOINHERIT LOGIN;
                    END IF;
                END $$;
                """
            )
            conn.execute(
                SQL("ALTER ROLE {} WITH LOGIN NOINHERIT PASSWORD {}").format(
                    Identifier(MCP_PLANNING_ROLE), Literal(self.password)
                )
            )
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (self.name,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    SQL("CREATE DATABASE {} OWNER {}").format(
                        Identifier(self.name), Identifier(MCP_PLANNING_ROLE)
                    )
                )
            conn.execute(
                SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(Identifier(self.name))
            )
            conn.execute(
                SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    Identifier(self.name), Identifier(MCP_PLANNING_ROLE)
                )
            )

    def upgrade_head(self, cluster: PrivatePostgresCluster) -> None:
        url = self.owner_url(cluster)
        env = {
            **os.environ,
            "DATABASE_URL": url,
            "PLANNING_DATABASE_URL": url,
            "INTERNAL_JWT_SECRET": self.jwt_secret,
        }
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(PLANNING_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"planning alembic upgrade failed:\n{result.stderr}")

    def owner_url(self, cluster: PrivatePostgresCluster | None = None) -> str:
        resolved = cluster if cluster is not None else planning_postgres.cluster()
        return (
            f"postgresql://{MCP_PLANNING_ROLE}:{self.password}@"
            f"{resolved.host}:{resolved.port}/{self.name}"
        )

    def admin_dsn(self, cluster: PrivatePostgresCluster | None = None) -> str:
        resolved = cluster if cluster is not None else planning_postgres.cluster()
        return resolved.admin_dsn(self.name)

    def drop(self) -> None:
        self.prepared = False
        if planning_postgres.started():
            planning_postgres.cluster().drop_database(self.name)

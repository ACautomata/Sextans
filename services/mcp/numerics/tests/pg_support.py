from __future__ import annotations

import atexit
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

SERVICE_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class TempDatabaseInfo:
    name: str
    host: str
    port: int
    admin_url: str
    owner_url: str
    superuser_url: str


class NumericsPostgresCluster:
    """Starts a disposable private Postgres in system tmp, or uses explicit CI DSN."""

    def __init__(self) -> None:
        self._temp_dir: Path | None = None
        self._pg_root: Path | None = None
        self._admin_base_dsn: str | None = None
        self._host = "127.0.0.1"
        self._port = 0
        self._user = "postgres"
        self._password = ""
        self._initialized = False

    def _bin(self, name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        pg_config = shutil.which("pg_config")
        if pg_config:
            try:
                bindir = subprocess.run(
                    [pg_config, "--bindir"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                ).stdout.strip()
                candidate = Path(bindir) / name
                if candidate.is_file():
                    return str(candidate)
            except (OSError, subprocess.TimeoutExpired):
                return None
        return None

    def _free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _start_private(self) -> bool:
        initdb = self._bin("initdb")
        pg_ctl = self._bin("pg_ctl")
        if not initdb or not pg_ctl:
            return False
        self._temp_dir = Path(tempfile.mkdtemp(prefix="sextans-numerics-pg-"))
        self._pg_root = self._temp_dir
        data_dir = self._pg_root / "data"
        sock_dir = self._pg_root / "sock"
        sock_dir.mkdir(parents=True, exist_ok=True)
        init = subprocess.run(
            [initdb, "-D", str(data_dir), "-U", "postgres", "--auth=trust", "--encoding=UTF8"],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if init.returncode != 0:
            return False
        port = self._free_port()
        started = subprocess.run(
            [
                pg_ctl,
                "-D",
                str(data_dir),
                "-l",
                str(self._pg_root / "postgres.log"),
                "-o",
                f"-p {port} -k {sock_dir} -c listen_addresses=127.0.0.1",
                "start",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if started.returncode != 0:
            return False
        self._host = "127.0.0.1"
        self._port = port
        self._user = "postgres"
        self._password = ""
        self._admin_base_dsn = (
            f"host={self._host} port={self._port} dbname=postgres "
            f"user=postgres connect_timeout=5"
        )
        return True

    def _try_external_dsn(self, dsn: str, host: str, port: int, user: str, password: str) -> bool:
        try:
            with psycopg.connect(dsn, connect_timeout=2, autocommit=True) as conn:
                conn.execute("SELECT 1")
        except psycopg.Error:
            return False
        self._admin_base_dsn = dsn
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        return True

    def _ensure_roles(self) -> None:
        if self._admin_base_dsn is None:
            return
        with psycopg.connect(self._admin_base_dsn, autocommit=True) as conn:
            conn.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_numerics') THEN
                        CREATE ROLE mcp_numerics NOINHERIT LOGIN PASSWORD 'mcp_numerics';
                    ELSE
                        ALTER ROLE mcp_numerics NOINHERIT LOGIN PASSWORD 'mcp_numerics';
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning') THEN
                        CREATE ROLE mcp_planning NOINHERIT LOGIN PASSWORD 'mcp_planning';
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning_read') THEN
                        CREATE ROLE mcp_planning_read NOLOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'control_plane') THEN
                        CREATE ROLE control_plane NOLOGIN;
                    END IF;
                END $$;
                """
            )

    def ensure_started(self) -> bool:
        if self._initialized:
            return self._admin_base_dsn is not None
        explicit = os.environ.get("NUMERICS_TEST_ADMIN_DSN")
        if explicit:
            parts = conninfo_to_dict(explicit)
            host = str(parts.get("host") or "127.0.0.1")
            port = int(parts.get("port") or 5432)
            user = str(parts.get("user") or "postgres")
            password = str(parts.get("password") or "")
            started = self._try_external_dsn(explicit, host, port, user, password)
        elif os.environ.get("POSTGRES_PORT") or os.environ.get("CI"):
            host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
            port = int(os.environ.get("POSTGRES_PORT", "5432"))
            user = os.environ.get("POSTGRES_USER", "postgres")
            password = os.environ.get("POSTGRES_PASSWORD", "postgres")
            dsn = (
                f"host={host} port={port} dbname=postgres user={user} "
                f"password={password} connect_timeout=3"
            )
            started = self._try_external_dsn(dsn, host, port, user, password)
            if not started:
                started = self._start_private()
        else:
            started = self._start_private()
            if not started:
                host, port, user, password = "127.0.0.1", 5432, "postgres", "postgres"
                dsn = (
                    f"host={host} port={port} dbname=postgres user={user} "
                    f"password={password} connect_timeout=2"
                )
                started = self._try_external_dsn(dsn, host, port, user, password)
        self._initialized = True
        if not started:
            return False
        self._ensure_roles()
        return True

    def create_database(self, prefix: str) -> TempDatabaseInfo:
        if not self.ensure_started() or self._admin_base_dsn is None:
            pytest.skip("PostgreSQL unavailable for numerics DB integration tests")
        name = f"{prefix}_{os.getpid()}_{uuid4().hex[:8]}"
        with psycopg.connect(self._admin_base_dsn, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
            conn.execute(f'GRANT CREATE ON DATABASE "{name}" TO mcp_numerics')
        user_part = f"user={self._user}"
        if self._password:
            user_part += f" password={self._password}"
        super_dsn = f"host={self._host} port={self._port} dbname={name} {user_part}"
        with psycopg.connect(super_dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA mcp_numerics AUTHORIZATION mcp_numerics")
            conn.execute("CREATE SCHEMA session AUTHORIZATION control_plane")
            conn.execute(
                "CREATE TABLE session.tool_call "
                "(tool_call_id text PRIMARY KEY, tenant_id text, status text)"
            )
            conn.execute("ALTER TABLE session.tool_call OWNER TO control_plane")
            conn.execute("GRANT USAGE ON SCHEMA session TO mcp_planning_read")
            conn.execute("GRANT SELECT ON session.tool_call TO mcp_planning_read")
        auth_user = quote(self._user)
        auth_pass = f":{quote(self._password)}" if self._password else ""
        super_url = f"postgresql://{auth_user}{auth_pass}@{self._host}:{self._port}/{name}"
        owner_url = (
            f"postgresql://mcp_numerics:mcp_numerics@{self._host}:{self._port}/{name}"
        )
        return TempDatabaseInfo(
            name=name,
            host=self._host,
            port=self._port,
            admin_url=super_dsn,
            owner_url=owner_url,
            superuser_url=super_url,
        )

    def drop_database(self, info: TempDatabaseInfo) -> None:
        if self._admin_base_dsn is None:
            return
        with psycopg.connect(self._admin_base_dsn, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{info.name}" WITH (FORCE)')

    def stop(self) -> None:
        if self._pg_root is not None:
            pg_ctl = self._bin("pg_ctl")
            data_dir = self._pg_root / "data"
            if pg_ctl and (data_dir / "postmaster.pid").exists():
                subprocess.run(
                    [pg_ctl, "-D", str(data_dir), "stop", "-m", "immediate"],
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)


cluster = NumericsPostgresCluster()
atexit.register(cluster.stop)


class AlembicRunner:
    def run(self, database: TempDatabaseInfo, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "DATABASE_URL": database.owner_url,
            "NUMERICS_DATABASE_URL": database.owner_url,
        }
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=str(SERVICE_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )


class DatabaseFixtureFactory:
    def __init__(self) -> None:
        self._alembic = AlembicRunner()

    @contextmanager
    def migrated_database(self, prefix: str = "test_numerics_t4") -> Iterator[TempDatabaseInfo]:
        info = cluster.create_database(prefix)
        try:
            result = self._alembic.run(info, "upgrade", "head")
            if result.returncode != 0:
                raise RuntimeError(f"alembic upgrade failed: {result.stderr}")
            yield info
        finally:
            cluster.drop_database(info)


alembic_runner = AlembicRunner()
fixture_factory = DatabaseFixtureFactory()

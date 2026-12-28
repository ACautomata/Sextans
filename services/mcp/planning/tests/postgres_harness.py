from __future__ import annotations

import asyncio
import atexit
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
from typing import Any
from uuid import uuid4

import psycopg
import pytest
import uvicorn
from psycopg.sql import SQL, Identifier, Literal

REPO_ROOT = Path(__file__).resolve().parents[4]
CONTROL_PLANE_ROOT = REPO_ROOT / "services" / "control-plane"
PLANNING_ROOT = REPO_ROOT / "services" / "mcp" / "planning"
ROLE_PASSWORD = "planning_itest_password"

DJANGO_MIGRATE_SNIPPET = (
    "import django;"
    "django.setup();"
    "from django.core.management import call_command;"
    "call_command('migrate', database='default', verbosity=0, interactive=False);"
    "call_command('migrate', database='session', verbosity=0, interactive=False);"
)


class PlanningPostgresCluster:
    """Private PostgreSQL cluster in system tmp; never uses external shared servers."""

    def __init__(self) -> None:
        self.tmp_dir: str | None = None
        self.host = "127.0.0.1"
        self.port: int = 5432
        self.user = "postgres"
        self.password = "postgres"
        self.started = False
        self.external = False
        self.template_db: str | None = None
        self.pg_ctl: str | None = None

    @property
    def data_dir(self) -> str | None:
        return str(Path(self.tmp_dir) / "data") if self.tmp_dir else None

    def _binary(self, name: str) -> str | None:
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

    def _free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _require_private_cluster(self) -> None:
        if self.external:
            raise RuntimeError(
                "planning integration tests refuse to mutate roles on a non-private "
                "PostgreSQL instance"
            )

    def ensure_started(self) -> PlanningPostgresCluster:
        self._require_private_cluster()
        if self.started:
            return self
        initdb = self._binary("initdb")
        pg_ctl = self._binary("pg_ctl")
        if initdb and pg_ctl:
            try:
                self._start_private(initdb, pg_ctl)
            except Exception as exc:
                self.stop()
                pytest.fail(f"private PostgreSQL startup failed: {exc}")
            return self
        pytest.skip("PostgreSQL server binaries (initdb/pg_ctl) unavailable")

    def _start_private(self, initdb: str, pg_ctl: str) -> None:
        tmp_dir = tempfile.mkdtemp(prefix="sextans-planning-pg-", dir=tempfile.gettempdir())
        self.tmp_dir = tmp_dir
        data_dir = str(Path(tmp_dir) / "data")
        self.pg_ctl = pg_ctl
        port = self._free_port()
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
                f"-p {port} -k {tmp_dir} -c listen_addresses=127.0.0.1 -c max_connections=200",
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
        self.port = port
        self.user = "postgres"
        self.password = "postgres"
        self.started = True
        atexit.register(self.stop)

    def admin_url(self) -> str:
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/postgres"

    def url(self, dbname: str, user: str | None = None, password: str | None = None) -> str:
        u = user or self.user
        p = self.password if password is None and user is None else (password or "")
        return f"postgresql://{u}:{p}@{self.host}:{self.port}/{dbname}"

    def dsn(self, dbname: str, user: str | None = None, password: str | None = None) -> str:
        u = user or self.user
        p = self.password if password is None and user is None else (password or "")
        return (
            f"host={self.host} port={self.port} dbname={dbname} "
            f"user={u} password={p} connect_timeout=10"
        )

    def owner_url(self, dbname: str) -> str:
        return self.url(dbname, user="mcp_planning", password=ROLE_PASSWORD)

    def ensure_template(self) -> str:
        self.ensure_started()
        if self.template_db is not None:
            return self.template_db
        name = f"planning_template_{os.getpid()}_{uuid4().hex[:8]}"
        with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
            conn.execute(SQL("CREATE DATABASE {}").format(Identifier(name)))
        with psycopg.connect(self.dsn(name), autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS identity")
            conn.execute("CREATE SCHEMA IF NOT EXISTS session")
        self._run_django_migrations(name)
        self._prepare_planning_owner_and_roles(name)
        self._alembic(name, "upgrade", "head")
        self.template_db = name
        return name

    def _run_django_migrations(self, name: str) -> None:
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_DEBUG": "true",
            "DJANGO_SECRET_KEY": "planning-itest-secret-key-0123456789abcdef",
            "POSTGRES_HOST": self.host,
            "POSTGRES_PORT": str(self.port),
            "POSTGRES_DB": name,
            "POSTGRES_USER": self.user,
            "POSTGRES_PASSWORD": self.password,
            "PYTHONPATH": os.pathsep.join([str(CONTROL_PLANE_ROOT), str(REPO_ROOT / "services")]),
        }
        result = subprocess.run(
            [sys.executable, "-c", DJANGO_MIGRATE_SNIPPET],
            cwd=str(CONTROL_PLANE_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Django session migrations failed:\n{result.stderr}")

    def _ensure_cluster_roles(self) -> None:
        self._require_private_cluster()
        with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
            conn.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning') THEN
                        CREATE ROLE mcp_planning NOINHERIT LOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_numerics') THEN
                        CREATE ROLE mcp_numerics NOINHERIT LOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning_read') THEN
                        CREATE ROLE mcp_planning_read NOLOGIN;
                    END IF;
                END $$;
                """
            )
            for role in ("mcp_planning", "mcp_numerics"):
                conn.execute(
                    SQL("ALTER ROLE {} WITH LOGIN NOINHERIT PASSWORD {}").format(
                        Identifier(role), Literal(ROLE_PASSWORD)
                    )
                )
            conn.execute("GRANT mcp_planning_read TO mcp_planning")

    def _prepare_planning_owner_and_roles(self, name: str) -> None:
        self._ensure_cluster_roles()
        with psycopg.connect(self.dsn(name), autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS mcp_planning")
            conn.execute("ALTER SCHEMA mcp_planning OWNER TO mcp_planning")
            conn.execute(
                SQL("GRANT CREATE ON DATABASE {} TO mcp_planning").format(Identifier(name))
            )
            conn.execute("GRANT USAGE ON SCHEMA session TO mcp_planning_read")
            conn.execute("GRANT SELECT ON session.tool_call TO mcp_planning_read")

    def _alembic(self, name: str, *args: str) -> subprocess.CompletedProcess[str]:
        url = self.owner_url(name)
        env = {
            **os.environ,
            "DATABASE_URL": url,
            "PLANNING_DATABASE_URL": url,
            "INTERNAL_JWT_SECRET": "planning-itest-secret-key-0123456789abcdef",
        }
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=str(PLANNING_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Alembic {' '.join(args)} failed:\n{result.stderr}")
        return result

    def alembic_upgrade_head(self, name: str) -> None:
        self._alembic(name, "upgrade", "head")

    def alembic_downgrade_base(self, name: str) -> None:
        self._alembic(name, "downgrade", "base")

    def create_database(self) -> str:
        template = self.ensure_template()
        name = f"planning_test_{uuid4().hex[:12]}"
        with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
            conn.execute(
                SQL("CREATE DATABASE {} TEMPLATE {}").format(Identifier(name), Identifier(template))
            )
        return name

    def create_raw_database(self) -> str:
        self.ensure_started()
        self._ensure_cluster_roles()
        name = f"planning_raw_{uuid4().hex[:12]}"
        try:
            with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
                conn.execute(SQL("CREATE DATABASE {}").format(Identifier(name)))
                conn.execute(
                    SQL("GRANT CREATE ON DATABASE {} TO mcp_planning").format(Identifier(name))
                )
        except Exception:
            self.drop_database(name)
            raise
        return name

    def drop_database(self, name: str) -> None:
        try:
            with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
                conn.execute(
                    SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(Identifier(name))
                )
        except Exception:
            pass

    def stop(self) -> None:
        if self.template_db is not None:
            self.drop_database(self.template_db)
            self.template_db = None
        if self.started and self.data_dir and self.pg_ctl:
            subprocess.run(
                [self.pg_ctl, "-D", self.data_dir, "stop", "-m", "immediate", "-w"],
                capture_output=True,
                check=False,
                timeout=30,
            )
            self.started = False
        if self.tmp_dir:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self.tmp_dir = None


class PlanningClusterHolder:
    def __init__(self) -> None:
        self._cluster: PlanningPostgresCluster | None = None

    def cluster(self) -> PlanningPostgresCluster:
        if self._cluster is None:
            self._cluster = PlanningPostgresCluster().ensure_started()
        return self._cluster

    @classmethod
    @pytest.fixture(scope="session")
    def planning_cluster(cls) -> Iterator[PlanningPostgresCluster]:
        cluster = holder.cluster()
        try:
            yield cluster
        finally:
            cluster.stop()


holder = PlanningClusterHolder()


class LiveAppServer:
    def __init__(self, app: Any) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None
        self.base_url = ""

    async def start(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(self._app, log_level="error", lifespan="on")
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        for _ in range(500):
            if self._server.started:
                break
            await asyncio.sleep(0.01)
        if not self._server.started:
            raise RuntimeError("planning test server did not start")
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task


DEFAULT_INPUT = '{"params": {"x": 1}}'
DEFAULT_OUTPUT = '{"run_status": "succeeded", "run_id": "r-1", "metrics": {"m": 2}}'


@dataclass(frozen=True)
class DbHandle:
    cluster: PlanningPostgresCluster
    name: str

    def owner_url(self) -> str:
        return self.cluster.owner_url(self.name)

    def url(self) -> str:
        return self.owner_url()

    def admin_dsn(self) -> str:
        return self.cluster.dsn(self.name)

    def role_dsn(self, role: str) -> str:
        return self.cluster.dsn(self.name, user=role, password=ROLE_PASSWORD)


class ToolCallSeeder:
    def seed_session(self, db: DbHandle, tenant_id: str, session_id: str, user_id: str) -> None:
        with psycopg.connect(db.admin_dsn()) as conn:
            conn.execute(
                "INSERT INTO session.session (id, tenant_id, user_id, kind, status, "
                "review_mode, run_state, depth, waiting_for, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'research_task', 'active', 'auto', 'idle', 0, "
                "'[]'::jsonb, now(), now())",
                (session_id, tenant_id, user_id),
            )

    def seed_tool_call(
        self,
        db: DbHandle,
        tenant_id: str,
        session_id: str,
        tool_call_id: str,
        *,
        tool_name: str = "solve_model",
        mcp_server: str = "numerics",
        status: str = "success",
        review_result: str | None = "allow",
        input_json: str = DEFAULT_INPUT,
        output_json: str | None = DEFAULT_OUTPUT,
    ) -> None:
        with psycopg.connect(db.admin_dsn()) as conn:
            conn.execute(
                "INSERT INTO session.tool_call (id, tenant_id, session_id, tool_call_id, "
                "mcp_server, tool_name, input, output, status, review_result, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, now())",
                (
                    str(uuid4()),
                    tenant_id,
                    session_id,
                    tool_call_id,
                    mcp_server,
                    tool_name,
                    input_json,
                    output_json,
                    status,
                    review_result,
                ),
            )

    def insert_submission_sql(self, suffix: str = "1") -> str:
        sub_id = uuid4()
        return (
            "INSERT INTO mcp_planning.report_submission ("
            "id, tenant_id, session_id, user_id, submission_kind, payload, input_hash, "
            "validation, validation_status, passed, rule_set_version, implementation_version, "
            "evidence_snapshot, evidence_hash, reason) VALUES ("
            f"'{sub_id}', gen_random_uuid(), gen_random_uuid(), 'user-1', 'submit', '{{}}', "
            f"'h{suffix}', '{{}}', 'failed', false, 'v1', 'i1', '[]', 'eh{suffix}', '未通过')"
        )

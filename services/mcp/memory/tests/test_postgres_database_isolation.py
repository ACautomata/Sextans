from __future__ import annotations

import asyncio
import glob
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from memory.adapter.db.index import PostgresMemoryIndexRepository, PostgresRawReferenceRepository
from memory.adapter.db.postgres import PostgresHotNoteRepository, PostgresTaskAccessRepository
from memory.adapter.sql.postgres import PostgresMemoryQuery
from memory.application.hotnote.model import ActorIdentity
from memory.application.index.access import MemoryAuthorization
from memory.application.index.query import QueryMemoryIndex
from memory.application.index.use_case import MemoryIndexUseCase
from psycopg import sql
from sextans.contracts.memory import MemoryIndexCreateInput, MemoryIndexQueryInput
from test_memory_infrastructure import MemoryDatabase

REPO_ROOT = Path(__file__).resolve().parents[4]


class PrivatePostgresInstance:
    """Disposable PostgreSQL cluster under system tmp with its own unix socket directory."""

    def __init__(self) -> None:
        self.tmp_dir: str | None = None
        self.port: int | None = None
        self.pg_ctl: str | None = None

    def find_binary(self, name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        candidates: list[str] = []
        for pattern in (
            "/opt/homebrew/opt/postgresql@*/bin",
            "/opt/homebrew/bin",
            "/usr/local/opt/postgresql@*/bin",
            "/usr/local/bin",
            "/usr/lib/postgresql/*/bin",
        ):
            candidates.extend(sorted(glob.glob(f"{pattern}/{name}"), reverse=True))
        for candidate in candidates:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        pg_config = shutil.which("pg_config")
        if pg_config:
            out = subprocess.run(
                [pg_config, "--bindir"], capture_output=True, text=True, check=False
            )
            candidate = str(Path(out.stdout.strip()) / name)
            if out.returncode == 0 and Path(candidate).is_file():
                return candidate
        return None

    def start(self) -> None:
        initdb = self.find_binary("initdb")
        pg_ctl = self.find_binary("pg_ctl")
        if not initdb or not pg_ctl:
            raise RuntimeError("PostgreSQL server binaries (initdb/pg_ctl) are required")
        self.tmp_dir = tempfile.mkdtemp(prefix="sextans-isolation-pg-", dir=tempfile.gettempdir())
        os.chmod(self.tmp_dir, 0o700)
        self.pg_ctl = pg_ctl
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = int(sock.getsockname()[1])
        data_dir = str(Path(self.tmp_dir) / "data")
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
                    f"-p {self.port} -k {self.tmp_dir} "
                    f"-c listen_addresses=127.0.0.1 -c max_connections=200",
                    "-l",
                    str(Path(self.tmp_dir) / "postgres.log"),
                    "start",
                    "-w",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except BaseException:
            self.stop()
            raise

    def admin_dsn(self, database: str = "postgres") -> str:
        return (
            f"host=127.0.0.1 port={self.port} dbname={database} "
            "user=postgres password=postgres connect_timeout=10"
        )

    def stop(self) -> None:
        if self.pg_ctl and self.tmp_dir and Path(self.tmp_dir, "data").exists():
            subprocess.run(
                [self.pg_ctl, "-D", str(Path(self.tmp_dir, "data")), "stop", "-m", "fast", "-w"],
                capture_output=True,
                check=False,
                timeout=30,
            )
        if self.tmp_dir:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self.tmp_dir = None


class TestDatabaseIsolationFixtures:
    @pytest.fixture(scope="session")
    @classmethod
    def isolation_pg(cls) -> Iterator[PrivatePostgresInstance]:
        instance = PrivatePostgresInstance()
        instance.start()
        try:
            yield instance
        finally:
            instance.stop()

    @pytest.fixture(autouse=True)
    def private_postgres_env(self, isolation_pg: PrivatePostgresInstance, monkeypatch):
        monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
        monkeypatch.setenv("POSTGRES_PORT", str(isolation_pg.port))
        monkeypatch.setenv("POSTGRES_USER", "postgres")
        monkeypatch.setenv("POSTGRES_PASSWORD", "postgres")
        monkeypatch.setenv("POSTGRES_DB", "sextans")
        monkeypatch.setenv(
            "DATABASE_URL",
            f"postgresql://postgres:postgres@127.0.0.1:{isolation_pg.port}/sextans",
        )
        yield


_fixtures = TestDatabaseIsolationFixtures()
isolation_pg = _fixtures.isolation_pg
private_postgres_env = _fixtures.private_postgres_env


class TestMemoryDatabaseRoleIsolation:
    def create_role_if_missing(self, conn, role: str, attributes: str) -> None:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
        if exists is None:
            conn.execute(
                sql.SQL("CREATE ROLE {} {}").format(sql.Identifier(role), sql.SQL(attributes))
            )

    async def exercise_least_privilege_index(self, database: MemoryDatabase) -> None:
        repo = await PostgresHotNoteRepository.connect(database.dsn(role=database.role))
        try:
            access = PostgresTaskAccessRepository(repo)
            identity = ActorIdentity(
                database.tenant_id, database.owner_id, database.session_id, "member"
            )
            use_case = MemoryIndexUseCase(
                PostgresMemoryIndexRepository(repo),
                access,
                PostgresRawReferenceRepository(repo),
            )
            with psycopg.connect(database.dsn()) as conn:
                raw_id = conn.execute("SELECT id FROM session.raw_archive_record").fetchone()[0]
            query = QueryMemoryIndex(
                PostgresMemoryQuery(repo, database.read_role), access, MemoryAuthorization()
            )
            created = await use_case.create(
                identity,
                MemoryIndexCreateInput(
                    session_id=database.session_id,
                    idempotency_key="isolation-check",
                    reason="隔离验证",
                    summary="仅视图可读",
                    tags=["隔离"],
                    record_refs=[raw_id],
                ),
            )
            result = await query.execute(
                identity,
                MemoryIndexQueryInput(
                    session_id=database.session_id,
                    sql=(
                        "SELECT summary FROM memory_index "
                        f"WHERE index_id = '{created.index.index_id}'"
                    ),
                ),
            )
            assert [row["summary"] for row in result.rows] == ["仅视图可读"]
            async with repo.pool.connection() as conn:
                await conn.execute("BEGIN")
                await conn.execute(f'SET LOCAL ROLE "{database.read_role}"')
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    await conn.execute("SELECT summary FROM mcp_memory.memory_index_revision")
                await conn.rollback()
            with (
                psycopg.connect(database.dsn(role=database.role)) as conn,
                pytest.raises(psycopg.errors.InsufficientPrivilege),
            ):
                conn.execute("UPDATE identity.user SET role='admin'")
        finally:
            await repo.close()

    def role_exists(self, cluster: PrivatePostgresInstance, role: str) -> bool:
        with psycopg.connect(cluster.admin_dsn()) as conn:
            return (
                conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
                is not None
            )

    def database_exists(self, cluster: PrivatePostgresInstance, name: str) -> bool:
        with psycopg.connect(cluster.admin_dsn()) as conn:
            return (
                conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone()
                is not None
            )

    def test_survives_preexisting_memory_roles_without_touching_shared_roles(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        with psycopg.connect(isolation_pg.admin_dsn(), autocommit=True) as conn:
            self.create_role_if_missing(conn, "mcp_memory", "NOLOGIN")
            self.create_role_if_missing(conn, "mcp_memory_read", "NOLOGIN")
            self.create_role_if_missing(
                conn, "mcp_memory_test", "LOGIN NOINHERIT PASSWORD 'preexisting-password'"
            )
            self.create_role_if_missing(conn, "mcp_memory_read_test", "NOLOGIN")
            conn.execute("GRANT mcp_memory_read TO mcp_memory_test WITH INHERIT FALSE")
            conn.execute("GRANT mcp_memory_read_test TO mcp_memory_test WITH INHERIT FALSE")

        with psycopg.connect(isolation_pg.admin_dsn()) as conn:
            before_state = self.shared_role_state(conn)

        database = MemoryDatabase()
        try:
            database.prepare()
            asyncio.run(self.exercise_least_privilege_index(database))
        finally:
            database.drop()

        assert not self.database_exists(isolation_pg, database.name)
        assert not self.role_exists(isolation_pg, database.role)
        assert not self.role_exists(isolation_pg, database.read_role)
        with psycopg.connect(isolation_pg.admin_dsn()) as conn:
            assert self.shared_role_state(conn) == before_state

    @staticmethod
    def shared_role_state(conn) -> tuple:
        state = {}
        for row in conn.execute(
            "SELECT rolname, rolpassword, rolcanlogin, rolinherit FROM pg_authid "
            "WHERE rolname IN ('mcp_memory_test', 'mcp_memory_read_test', 'mcp_memory_read') "
            "ORDER BY rolname"
        ).fetchall():
            state[row[0]] = (row[1], row[2], row[3])
        members = conn.execute(
            "SELECT r.rolname, m.rolname, am.inherit_option FROM pg_auth_members am "
            "JOIN pg_roles r ON r.oid = am.roleid "
            "JOIN pg_roles m ON m.oid = am.member "
            "WHERE r.rolname IN ('mcp_memory_test', 'mcp_memory_read_test', 'mcp_memory_read') "
            "   OR m.rolname IN ('mcp_memory_test', 'mcp_memory_read_test', 'mcp_memory_read') "
            "ORDER BY r.rolname, m.rolname"
        ).fetchall()
        return state, [tuple(row) for row in members]

    def test_parallel_instances_and_failed_prepare_clean_up_own_roles(
        self, isolation_pg: PrivatePostgresInstance, monkeypatch
    ) -> None:
        first = MemoryDatabase()
        second = MemoryDatabase()
        try:
            first.prepare()
            second.prepare()
            assert first.role != second.role
            assert first.read_role != second.read_role
            assert self.role_exists(isolation_pg, first.read_role)
            assert self.role_exists(isolation_pg, second.read_role)
        finally:
            second.drop()
            first.drop()
        assert not self.role_exists(isolation_pg, first.role)
        assert not self.role_exists(isolation_pg, first.read_role)
        assert not self.role_exists(isolation_pg, second.role)
        assert not self.role_exists(isolation_pg, second.read_role)

        failing = MemoryDatabase()
        real_run = subprocess.run

        def fail_alembic(args, **kwargs):
            if "alembic" in args:
                raise subprocess.CalledProcessError(1, args)
            return real_run(args, **kwargs)

        with monkeypatch.context() as patcher:
            patcher.setattr("test_postgres_database_isolation.subprocess.run", fail_alembic)
            with pytest.raises(subprocess.CalledProcessError):
                failing.prepare()

        assert not self.database_exists(isolation_pg, failing.name)
        assert not self.role_exists(isolation_pg, failing.role)
        assert not self.role_exists(isolation_pg, failing.read_role)


CONTROL_PLANE_PREPARER_SNIPPET = """
import sys

import django
import psycopg

django.setup()

from django.conf import settings
from services.control_plane_test_database import ControlPlaneTestDatabasePreparer

admin_dsn = (
    f"host={settings.DATABASES['default']['HOST']} port={settings.DATABASES['default']['PORT']} "
    "dbname=postgres user=postgres password=postgres"
)
expected_db = sys.argv[1]
use_atexit_only = sys.argv[2] == "atexit"

preparer = ControlPlaneTestDatabasePreparer()
preparer.prepare(include_memory=True)
assert not use_atexit_only

preparer.prepare(include_memory=True)
assert preparer.memory_role != "mcp_memory_test"

with psycopg.connect(admin_dsn, autocommit=True) as conn:
    granted_shared = conn.execute(
        "SELECT pg_has_role('mcp_memory_test', 'mcp_memory_read', 'MEMBER')"
    ).fetchone()[0]
    assert granted_shared is False, "preparer mutated shared mcp_memory_test membership"
    role_login = conn.execute(
        "SELECT rolcanlogin FROM pg_roles WHERE rolname='mcp_memory_read'"
    ).fetchone()[0]
    assert role_login is False

db = settings.DATABASES["default"]
role_dsn = (
    f"host={db['HOST']} port={db['PORT']} dbname={db['NAME']} "
    f"user={preparer.memory_role} password={preparer.memory_role_password}"
)
with psycopg.connect(role_dsn) as conn:
    with conn.transaction():
        conn.execute("SET LOCAL ROLE mcp_memory_read")
        conn.execute("SELECT count(*) FROM mcp_memory.memory_index_scoped").fetchone()
        try:
            with conn.transaction():
                conn.execute("SELECT count(*) FROM session.raw_archive_record").fetchone()
            raise AssertionError("mcp_memory_read must not read raw_archive_record")
        except psycopg.errors.InsufficientPrivilege:
            pass

with psycopg.connect(admin_dsn) as conn:
    database_name = conn.execute("SELECT current_database()").fetchone()[0]
assert database_name == "postgres"

preparer.cleanup()
preparer.cleanup()
with psycopg.connect(admin_dsn, autocommit=True) as conn:
    assert conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname=%s", (preparer.memory_role,)
    ).fetchone() is None
    assert conn.execute(
        "SELECT 1 FROM pg_database WHERE datname=%s", (expected_db,)
    ).fetchone() is None
"""


ATEXIT_PREPARER_SNIPPET = """
import django
django.setup()
from services.control_plane_test_database import ControlPlaneTestDatabase
ControlPlaneTestDatabase.prepare(include_memory=True)
print("PREPARED")
"""


class TestControlPlanePreparerRoleIsolation:
    def preparer_env(self, isolation_pg: PrivatePostgresInstance, db_name: str) -> dict[str, str]:
        pythonpath = [
            str(REPO_ROOT),
            str(REPO_ROOT / "services"),
            str(REPO_ROOT / "services" / "control-plane"),
            str(REPO_ROOT / "services" / "mcp" / "memory" / "src"),
        ]
        return {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(pythonpath),
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_DEBUG": "true",
            "DJANGO_SECRET_KEY": "test-django-secret-key-0123456789abcdef",
            "INTERNAL_JWT_SECRET": "test-internal-jwt-secret-0123456789",
            "ALLOW_DEV_DEFAULTS": "true",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": str(isolation_pg.port),
            "POSTGRES_DB": "sextans",
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": "postgres",
            "POSTGRES_TEST_DB": db_name,
            "REDIS_URL": "redis://127.0.0.1:6379/14",
        }

    def test_preparer_isolates_role_and_cleans_on_explicit_and_atexit_paths(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        with psycopg.connect(isolation_pg.admin_dsn(), autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname='mcp_memory'").fetchone()
            if exists is None:
                conn.execute("CREATE ROLE mcp_memory NOLOGIN")
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname='mcp_memory_test'"
            ).fetchone()
            if exists is None:
                conn.execute(
                    "CREATE ROLE mcp_memory_test LOGIN NOINHERIT PASSWORD 'untouched-password'"
                )
            # Clear any stale membership from earlier tests to assert we never add one.
            conn.execute("REVOKE mcp_memory_read FROM mcp_memory_test")

        explicit_db = f"test_cp_iso_explicit_{uuid.uuid4().hex[:8]}"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                CONTROL_PLANE_PREPARER_SNIPPET,
                explicit_db,
                "explicit",
            ],
            env=self.preparer_env(isolation_pg, explicit_db),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert result.returncode == 0, result.stderr

        atexit_db = f"test_cp_iso_atexit_{uuid.uuid4().hex[:8]}"
        exit_result = subprocess.run(
            [sys.executable, "-c", ATEXIT_PREPARER_SNIPPET],
            env=self.preparer_env(isolation_pg, atexit_db),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert exit_result.returncode == 0, exit_result.stderr
        assert "PREPARED" in exit_result.stdout

        with psycopg.connect(isolation_pg.admin_dsn(), autocommit=True) as conn:
            for db_name in (explicit_db, atexit_db):
                assert (
                    conn.execute(
                        "SELECT 1 FROM pg_database WHERE datname=%s", (db_name,)
                    ).fetchone()
                    is None
                )
            leftover_roles = conn.execute(
                "SELECT rolname FROM pg_roles WHERE rolname LIKE 'cp\\_mcp\\_memory\\_%'"
            ).fetchall()
            assert leftover_roles == []
            # Shared roles were never granted to each other by the preparer.
            assert (
                conn.execute(
                    "SELECT pg_has_role('mcp_memory_test', 'mcp_memory_read', 'MEMBER')"
                ).fetchone()[0]
                is False
            )


class TestSingleClusterOrderIsolation:
    def child_env(self, isolation_pg: PrivatePostgresInstance, tag: str) -> dict[str, str]:
        base = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
            if key in os.environ
        }
        pythonpath = [
            str(REPO_ROOT),
            str(REPO_ROOT / "services" / "mcp" / "memory" / "tests"),
        ]
        return {
            **base,
            "PYTHONPATH": os.pathsep.join(pythonpath),
            "DJANGO_DEBUG": "true",
            "DJANGO_SECRET_KEY": "test-django-secret-key-0123456789abcdef",
            "INTERNAL_JWT_SECRET": "test-internal-jwt-secret-0123456789",
            "ALLOW_DEV_DEFAULTS": "true",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": str(isolation_pg.port),
            "POSTGRES_DB": "sextans",
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": "postgres",
            "POSTGRES_TEST_DB": f"test_cp_order_{tag}_{uuid.uuid4().hex[:8]}",
            "DATABASE_URL": (
                f"postgresql://postgres:postgres@127.0.0.1:{isolation_pg.port}/sextans"
            ),
            "RATE_LIMIT_KEY_PREFIX": f"ratelimit:isolation:{tag}:{uuid.uuid4().hex[:6]}",
            "REDIS_URL": os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/13"),
        }

    def run_pytest(
        self, isolation_pg: PrivatePostgresInstance, tag: str, args: list[str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--tb=short",
                "-p",
                "no:cacheprovider",
                "-c",
                str(REPO_ROOT / "pyproject.toml"),
                "--rootdir",
                str(REPO_ROOT),
                *args,
            ],
            cwd=str(REPO_ROOT),
            env=self.child_env(isolation_pg, tag),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def assert_pytest_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

    def test_single_process_and_consecutive_control_plane_memory_control_plane(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        with psycopg.connect(isolation_pg.admin_dsn(), autocommit=True) as conn:
            # Seed the exact legacy cluster-level pollution from older runs.
            conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='mcp_memory') "
                "THEN CREATE ROLE mcp_memory NOLOGIN; END IF; END $$"
            )
            conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
                "rolname='mcp_memory_read') THEN CREATE ROLE mcp_memory_read NOLOGIN; "
                "END IF; END $$"
            )
            conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
                "rolname='mcp_memory_test') THEN CREATE ROLE mcp_memory_test LOGIN "
                "PASSWORD 'mcp_memory_test'; END IF; END $$"
            )
            conn.execute("GRANT mcp_memory_read TO mcp_memory_test WITH INHERIT FALSE")

        cp_file = "services/control-plane/tests/test_hot_note_api.py"
        issue126_large = (
            "services/agent-runtime/tests/test_issue126_runtime_acceptance.py"
            "::TestIssue126RuntimeAcceptance"
            "::test_large_tool_result_is_recovered_verbatim_through_hot_note_index_and_raw_mcp"
        )
        memory_files = [
            "services/mcp/memory/tests/test_memory_index_postgres.py",
            "services/mcp/memory/tests/test_memory_infrastructure.py",
        ]

        # 1. Single-process run across control-plane, memory and runtime suites.
        self.assert_pytest_ok(
            self.run_pytest(isolation_pg, "single", [cp_file, *memory_files, issue126_large])
        )

        # 2. Consecutive separate processes on the same cluster in polluting order.
        self.assert_pytest_ok(self.run_pytest(isolation_pg, "seq1", [cp_file]))
        self.assert_pytest_ok(self.run_pytest(isolation_pg, "seq2", memory_files))
        self.assert_pytest_ok(self.run_pytest(isolation_pg, "seq3", [cp_file, issue126_large]))

        with psycopg.connect(isolation_pg.admin_dsn()) as conn:
            leaked_dbs = conn.execute(
                "SELECT datname FROM pg_database WHERE datname LIKE 'test\\_sextans\\_memory\\_%'"
            ).fetchall()
            assert leaked_dbs == []

    def test_parallel_memory_and_control_plane_processes_on_same_cluster(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        cp_file = "services/control-plane/tests/test_hot_note_api.py"
        issue126_large = (
            "services/agent-runtime/tests/test_issue126_runtime_acceptance.py"
            "::TestIssue126RuntimeAcceptance"
            "::test_large_tool_result_is_recovered_verbatim_through_hot_note_index_and_raw_mcp"
        )
        memory_files = [
            "services/mcp/memory/tests/test_memory_index_postgres.py",
            "services/mcp/memory/tests/test_memory_infrastructure.py",
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            mem_future = pool.submit(self.run_pytest, isolation_pg, "par_mem", memory_files)
            cp_future = pool.submit(
                self.run_pytest, isolation_pg, "par_cp", [cp_file, issue126_large]
            )
            self.assert_pytest_ok(mem_future.result(timeout=320))
            self.assert_pytest_ok(cp_future.result(timeout=320))

    def test_memory_fixture_finally_cleans_roles_and_database_on_test_failure(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        tmp_dir = tempfile.mkdtemp(prefix="sextans-failing-mem-", dir=tempfile.gettempdir())
        try:
            test_file = Path(tmp_dir) / "test_intentional_failure.py"
            test_file.write_text(
                "from test_memory_infrastructure import memory_database  # noqa: F401\n\n\n"
                "def test_boom(memory_database):\n"
                "    raise RuntimeError('intentional memory test failure')\n",
                encoding="utf-8",
            )
            result = self.run_pytest(isolation_pg, "failing", [str(test_file)])
            assert result.returncode == 1, f"{result.stdout}\n{result.stderr}"
            assert "intentional memory test failure" in result.stdout
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with psycopg.connect(isolation_pg.admin_dsn()) as conn:
            roles = conn.execute(
                "SELECT rolname FROM pg_roles "
                "WHERE rolname LIKE 'mcp\\_memory\\_test\\_%' "
                "   OR rolname LIKE 'mcp\\_memory\\_read\\_test\\_%'"
            ).fetchall()
            dbs = conn.execute(
                "SELECT datname FROM pg_database WHERE datname LIKE 'test\\_sextans\\_memory\\_%'"
            ).fetchall()
            assert roles == []
            assert dbs == []


PREPARE_MEMORY_OWNERSHIP_SNIPPET = """
import sys

import django
import psycopg

django.setup()

from django.conf import settings
from django.core.management import call_command
from services.control_plane_test_database import ControlPlaneTestDatabasePreparer

mode = sys.argv[1]
db = settings.DATABASES["default"]
admin_dsn = (
    f"host={db['HOST']} port={db['PORT']} user={db['USER']} "
    f"password={db['PASSWORD']} dbname={db['NAME']}"
)
with psycopg.connect(admin_dsn, autocommit=True) as conn:
    conn.execute("CREATE SCHEMA IF NOT EXISTS identity")
    conn.execute("CREATE SCHEMA IF NOT EXISTS session")
call_command("migrate", database="default", verbosity=0, interactive=False)
call_command("migrate", database="session", verbosity=0, interactive=False)
preparer = ControlPlaneTestDatabasePreparer()
preparer.prepare_memory()
print(f"MEMORY_ROLE={preparer.memory_role}", flush=True)
if mode == "explicit":
    preparer.cleanup()
    preparer.cleanup()
"""

PREEXISTING_TEST_DB_SNIPPET = """
import sys

import django

django.setup()

import services.control_plane_test_database as preparer_module
from services.control_plane_test_database import ControlPlaneTestDatabasePreparer

mode = sys.argv[1]
preparer = ControlPlaneTestDatabasePreparer()
if mode == "fail":

    def fail_migrate(*args, **kwargs):
        raise RuntimeError("simulated migrate failure")

    preparer_module.call_command = fail_migrate
    try:
        preparer.prepare(include_memory=True)
    except RuntimeError as exc:
        assert "simulated migrate failure" in str(exc)
        print("CAUGHT_SIMULATED_FAILURE", flush=True)
    else:
        raise AssertionError("prepare() must propagate migrate failure")
else:
    preparer.prepare(include_memory=True)
    preparer.prepare(include_memory=True)
    preparer.cleanup()
print(f"MEMORY_ROLE={preparer.memory_role}", flush=True)
"""

RESERVED_DATABASE_SNIPPET = """
import sys

import django

django.setup()

from django.conf import settings
from services.control_plane_test_database import ControlPlaneTestDatabasePreparer

preparer = ControlPlaneTestDatabasePreparer()
refused = []
for candidate in sys.argv[1:]:
    settings.DATABASES["default"]["TEST"]["NAME"] = candidate
    try:
        preparer.prepare(include_memory=False)
    except ValueError:
        refused.append(candidate)
    else:
        raise AssertionError(f"prepare() accepted reserved database name {candidate!r}")
preparer.cleanup()
print(f"REFUSED={','.join(refused)}", flush=True)
"""


class TestPreparerDatabaseOwnership:
    def child_env(
        self, isolation_pg: PrivatePostgresInstance, business_db: str, test_db: str
    ) -> dict[str, str]:
        base = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
            if key in os.environ
        }
        pythonpath = [
            str(REPO_ROOT),
            str(REPO_ROOT / "services"),
            str(REPO_ROOT / "services" / "control-plane"),
            str(REPO_ROOT / "services" / "mcp" / "memory" / "src"),
        ]
        return {
            **base,
            "PYTHONPATH": os.pathsep.join(pythonpath),
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_DEBUG": "true",
            "DJANGO_SECRET_KEY": "test-django-secret-key-0123456789abcdef",
            "INTERNAL_JWT_SECRET": "test-internal-jwt-secret-0123456789",
            "ALLOW_DEV_DEFAULTS": "true",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": str(isolation_pg.port),
            "POSTGRES_DB": business_db,
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": "postgres",
            "POSTGRES_TEST_DB": test_db,
            "DATABASE_URL": (
                f"postgresql://postgres:postgres@127.0.0.1:{isolation_pg.port}/{business_db}"
            ),
            "REDIS_URL": "redis://127.0.0.1:6379/14",
        }

    def seed_database(self, isolation_pg: PrivatePostgresInstance, name: str) -> None:
        with psycopg.connect(isolation_pg.admin_dsn(), autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        with psycopg.connect(isolation_pg.admin_dsn(database=name), autocommit=True) as conn:
            conn.execute(
                "CREATE TABLE public.ownership_canary "
                "(label text PRIMARY KEY, value integer NOT NULL)"
            )
            conn.execute("INSERT INTO public.ownership_canary VALUES ('keep', 7)")

    def assert_canary_intact(self, isolation_pg: PrivatePostgresInstance, name: str) -> None:
        with psycopg.connect(isolation_pg.admin_dsn()) as conn:
            assert (
                conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone()
                is not None
            ), f"database {name} was dropped"
        with psycopg.connect(isolation_pg.admin_dsn(database=name)) as conn:
            row = conn.execute(
                "SELECT value FROM public.ownership_canary WHERE label='keep'"
            ).fetchone()
            assert row is not None and row[0] == 7, f"database {name} lost pre-existing data"

    def role_exists(self, isolation_pg: PrivatePostgresInstance, role: str) -> bool:
        with psycopg.connect(isolation_pg.admin_dsn()) as conn:
            return (
                conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
                is not None
            )

    def run_child(
        self,
        isolation_pg: PrivatePostgresInstance,
        business_db: str,
        test_db: str,
        snippet: str,
        *args: str,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-c", snippet, *args],
            cwd=str(REPO_ROOT),
            env=self.child_env(isolation_pg, business_db, test_db),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
        return result

    def memory_role_from(self, result: subprocess.CompletedProcess[str]) -> str:
        for line in result.stdout.splitlines():
            if line.startswith("MEMORY_ROLE="):
                return line.split("=", 1)[1].strip()
        raise AssertionError(f"missing MEMORY_ROLE marker in {result.stdout!r}")

    @pytest.mark.parametrize("mode", ["explicit", "atexit"])
    def test_prepare_memory_never_drops_business_database_on_cleanup_or_atexit(
        self, isolation_pg: PrivatePostgresInstance, mode: str
    ) -> None:
        business_db = f"preexisting_biz_{uuid.uuid4().hex[:10]}"
        self.seed_database(isolation_pg, business_db)

        result = self.run_child(
            isolation_pg,
            business_db,
            f"unused_test_{uuid.uuid4().hex[:8]}",
            PREPARE_MEMORY_OWNERSHIP_SNIPPET,
            mode,
        )

        assert self.role_exists(isolation_pg, self.memory_role_from(result)) is False
        self.assert_canary_intact(isolation_pg, business_db)

    def test_failed_prepare_never_drops_preexisting_test_database(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        business_db = f"preexisting_biz_{uuid.uuid4().hex[:10]}"
        preexisting_test_db = f"preexisting_test_{uuid.uuid4().hex[:10]}"
        self.seed_database(isolation_pg, business_db)
        self.seed_database(isolation_pg, preexisting_test_db)

        result = self.run_child(
            isolation_pg, business_db, preexisting_test_db, PREEXISTING_TEST_DB_SNIPPET, "fail"
        )

        assert "CAUGHT_SIMULATED_FAILURE" in result.stdout
        assert self.role_exists(isolation_pg, self.memory_role_from(result)) is False
        self.assert_canary_intact(isolation_pg, preexisting_test_db)
        self.assert_canary_intact(isolation_pg, business_db)

    def test_repeated_prepare_and_cleanup_never_drop_preexisting_test_database(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        business_db = f"preexisting_biz_{uuid.uuid4().hex[:10]}"
        preexisting_test_db = f"preexisting_test_{uuid.uuid4().hex[:10]}"
        self.seed_database(isolation_pg, business_db)
        self.seed_database(isolation_pg, preexisting_test_db)

        result = self.run_child(
            isolation_pg, business_db, preexisting_test_db, PREEXISTING_TEST_DB_SNIPPET, "success"
        )

        assert self.role_exists(isolation_pg, self.memory_role_from(result)) is False
        self.assert_canary_intact(isolation_pg, preexisting_test_db)
        self.assert_canary_intact(isolation_pg, business_db)

    def test_prepare_refuses_reserved_and_business_database_names_without_dropping(
        self, isolation_pg: PrivatePostgresInstance
    ) -> None:
        business_db = f"preexisting_biz_{uuid.uuid4().hex[:10]}"
        self.seed_database(isolation_pg, business_db)
        reserved = [business_db, "postgres", "template1"]

        result = self.run_child(
            isolation_pg,
            business_db,
            business_db,
            RESERVED_DATABASE_SNIPPET,
            *reserved,
        )

        refused_lines = [line for line in result.stdout.splitlines() if line.startswith("REFUSED=")]
        assert refused_lines, result.stdout
        assert refused_lines[-1].split("=", 1)[1].split(",") == reserved
        self.assert_canary_intact(isolation_pg, business_db)
        with psycopg.connect(isolation_pg.admin_dsn()) as conn:
            assert (
                conn.execute("SELECT 1 FROM pg_database WHERE datname='postgres'").fetchone()
                is not None
            )

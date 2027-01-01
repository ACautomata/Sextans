from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from memory.adapter.db.postgres import PostgresHotNoteRepository, PostgresTaskAccessRepository
from memory.application.hotnote.model import ActorIdentity, HotNoteConflict
from memory.application.hotnote.use_case import HotNoteUseCase
from psycopg import sql
from sextans.contracts.memory import HotNoteContent

_session_baseline = importlib.import_module(
    "adapter.db.session.migrations.0001_initial"
)


class MemoryDatabase:
    def __init__(self) -> None:
        self.token = uuid4().hex
        self.name = f"test_sextans_memory_{os.getpid()}_{self.token[:8]}"
        self.host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
        self.port = os.environ.get("POSTGRES_PORT", "5432")
        self.user = os.environ.get("POSTGRES_USER", "postgres")
        self.password = os.environ.get("POSTGRES_PASSWORD", "postgres")
        self.tenant_id = uuid4()
        self.owner_id = uuid4()
        self.session_id = uuid4()

    @property
    def role(self) -> str:
        return f"mcp_memory_test_{self.token[:12]}"

    @property
    def read_role(self) -> str:
        return f"mcp_memory_read_test_{self.token[:12]}"

    @property
    def role_password(self) -> str:
        return self.token[12:]

    def dsn(self, database: str | None = None, role: str | None = None) -> str:
        password = self.password if role is None else self.role_password
        return (
            f"host={self.host} port={self.port} dbname={database or self.name} "
            f"user={role or self.user} password={password}"
        )

    def prepare(self) -> None:
        try:
            self._prepare_database()
        except BaseException:
            self.drop()
            raise

    def _prepare_database(self) -> None:
        with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
            conn.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.name))
            )
        with psycopg.connect(self.dsn(), autocommit=True) as conn:
            conn.execute("CREATE SCHEMA identity")
            conn.execute("CREATE SCHEMA session")
            conn.execute("CREATE SCHEMA mcp_memory")
            conn.execute("CREATE TABLE identity.tenant (id uuid PRIMARY KEY, name text)")
            conn.execute(
                "CREATE TABLE identity.user (id uuid PRIMARY KEY, tenant_id "
                "uuid, role text, is_active boolean)"
            )
            conn.execute(
                "CREATE TABLE session.session (id uuid PRIMARY KEY, "
                "tenant_id uuid, user_id uuid, kind text, status text)"
            )
            conn.execute(
                """CREATE TABLE session.raw_archive_record (
                id uuid PRIMARY KEY, tenant_id uuid NOT NULL, session_id uuid NOT NULL,
                user_id uuid NOT NULL, run_id text NOT NULL, sequence bigint NOT NULL,
                actor_kind text NOT NULL, actor_id text NOT NULL DEFAULT 'main',
                role text NOT NULL, kind text NOT NULL,
                sha256 text NOT NULL, source text NOT NULL DEFAULT 'raw_runtime',
                complete boolean NOT NULL DEFAULT true, completed_at timestamptz,
                integrity text NOT NULL DEFAULT 'complete'
            )"""
            )
            conn.execute(
                """CREATE TABLE session.raw_archive_search_entry (
                record_id uuid PRIMARY KEY, tenant_id uuid NOT NULL,
                user_id uuid NOT NULL, session_id uuid NOT NULL,
                actor_kind text NOT NULL, actor_id text NOT NULL,
                role text NOT NULL, kind text NOT NULL, sequence bigint NOT NULL,
                content_text text NOT NULL, tsv_bigram tsvector NOT NULL,
                sha256 text NOT NULL, byte_length bigint NOT NULL,
                created_at timestamptz NOT NULL,
                CONSTRAINT raw_archive_search_kind_canonical CHECK (kind <> 'model.request')
            )"""
            )
            conn.execute(
                "CREATE UNIQUE INDEX raw_archive_search_session_seq_idx "
                "ON session.raw_archive_search_entry (session_id, sequence)"
            )
            conn.execute(
                "CREATE INDEX raw_archive_search_bigram_gin "
                "ON session.raw_archive_search_entry USING gin (tsv_bigram)"
            )
            conn.execute(_session_baseline.RAW_ARCHIVE_SEARCH_TRGM_SQL)
            conn.execute("INSERT INTO identity.tenant VALUES (%s, 'tenant')", (self.tenant_id,))
            conn.execute(
                "INSERT INTO identity.user VALUES (%s,%s,'member',true)",
                (self.owner_id, self.tenant_id),
            )
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (self.session_id, self.tenant_id, self.owner_id),
            )
            conn.execute(
                """INSERT INTO session.raw_archive_record (
                id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,role,kind,
                sha256,completed_at) VALUES (%s,%s,%s,%s,'run-1',1,
                'main_assistant','member','tool_call.completed',%s,now())""",
                (uuid4(), self.tenant_id, self.session_id, self.owner_id, "a" * 64),
            )
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(self.role), sql.Literal(self.role_password)
                )
            )
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(self.read_role)))
            conn.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(self.name), sql.Identifier(self.role)
                )
            )
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA identity, session, mcp_memory TO {}").format(
                    sql.Identifier(self.role)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON identity.user, session.session TO {}").format(
                    sql.Identifier(self.role)
                )
            )
            conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
                "rolname = 'mcp_memory_read') THEN CREATE ROLE mcp_memory_read NOLOGIN; "
                "END IF; END $$"
            )
        env = dict(os.environ)
        env["MEMORY_DATABASE_URL"] = (
            f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"
        )
        root = Path(__file__).parents[1]
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=root, env=env, check=True
        )
        with psycopg.connect(self.dsn(), autocommit=True) as conn:
            conn.execute(
                sql.SQL(
                    "GRANT SELECT, INSERT, UPDATE ON "
                    "mcp_memory.hot_note_current, mcp_memory.hot_note_revision, "
                    "mcp_memory.memory_event TO {}"
                ).format(sql.Identifier(self.role))
            )
            conn.execute(
                sql.SQL("GRANT SELECT, INSERT ON mcp_memory.memory_index_revision TO {}").format(
                    sql.Identifier(self.role)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON mcp_memory.memory_index_scoped TO {}").format(
                    sql.Identifier(self.role)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON session.raw_archive_record TO {}").format(
                    sql.Identifier(self.role)
                )
            )
            conn.execute(
                sql.SQL("GRANT {} TO {} WITH INHERIT FALSE").format(
                    sql.Identifier(self.read_role), sql.Identifier(self.role)
                )
            )
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA mcp_memory TO {}").format(
                    sql.Identifier(self.read_role)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON mcp_memory.memory_index_scoped TO {}").format(
                    sql.Identifier(self.read_role)
                )
            )
            # Migration 0002 transfers memory_index_revision ownership to mcp_memory when that
            # role pre-exists on the cluster; grant it schema USAGE like initdb AUTHORIZATION does.
            conn.execute(
                "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory') "
                "THEN GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory; END IF; END $$"
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON session.raw_archive_search_entry TO {}").format(
                    sql.Identifier(self.role)
                )
            )
            conn.execute(
                sql.SQL(
                    "GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO {}"
                ).format(sql.Identifier(self.role))
            )
            conn.execute(
                sql.SQL(
                    "GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO {}"
                ).format(sql.Identifier(self.read_role))
            )
            conn.execute(
                sql.SQL(
                    "REVOKE ALL ON session.raw_archive_record, session.raw_archive_search_entry "
                    "FROM {}"
                ).format(sql.Identifier(self.read_role))
            )

    def drop(self) -> None:
        try:
            with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
                conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(self.name)
                    )
                )
        finally:
            with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
                try:
                    conn.execute(
                        sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(self.read_role))
                    )
                finally:
                    conn.execute(
                        sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(self.role))
                    )


class MemoryDatabaseFixtures:
    @pytest.fixture
    def memory_database(self):
        database = MemoryDatabase()
        try:
            database.prepare()
            yield database
        finally:
            database.drop()


_fixtures = MemoryDatabaseFixtures()
memory_database = _fixtures.memory_database


class TestMemoryInfrastructure:
    async def test_real_role_atomic_history_and_no_archive_or_identity_write(
        self,
        memory_database: MemoryDatabase,
    ) -> None:
        repository = await PostgresHotNoteRepository.connect(
            memory_database.dsn(role=memory_database.role) + " options='-c search_path=mcp_memory'"
        )
        access = PostgresTaskAccessRepository(repository)
        identity = ActorIdentity(
            memory_database.tenant_id,
            memory_database.owner_id,
            memory_database.session_id,
            "member",
        )
        use_case = HotNoteUseCase(repository, access)
        try:
            first = await use_case.update(
                identity,
                memory_database.session_id,
                0,
                HotNoteContent(goal="目标", retrieval_manual="SELECT * FROM somewhere"),
            )
            second = await use_case.update(
                identity, memory_database.session_id, 1, HotNoteContent(goal="新目标")
            )
            assert second.note.previous_sha256 == first.note.content_sha256
            assert [
                row.version
                for row in (await use_case.history(identity, memory_database.session_id)).versions
            ] == [2, 1]
            pool = repository._pool
            for statement in (
                "UPDATE session.raw_archive_record SET sha256='bypass'",
                "UPDATE session.session SET kind='bypass'",
                "UPDATE identity.user SET role='admin'",
                "DELETE FROM mcp_memory.hot_note_revision",
                "DELETE FROM mcp_memory.memory_event",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    async with pool.connection() as conn:
                        await conn.execute(statement)
        finally:
            await repository.close()
        with psycopg.connect(memory_database.dsn()) as conn:
            assert (
                conn.execute("SELECT sha256 FROM session.raw_archive_record").fetchone()[0]
                == "a" * 64
            )
            assert (
                conn.execute("SELECT count(*) FROM mcp_memory.hot_note_revision").fetchone()[0] == 2
            )
            assert conn.execute("SELECT count(*) FROM mcp_memory.memory_event").fetchone()[0] == 2
            assert (
                conn.execute(
                    "SELECT content->>'retrieval_manual' FROM "
                    "mcp_memory.hot_note_revision WHERE version=1"
                ).fetchone()[0]
                == "SELECT * FROM somewhere"
            )

    async def test_real_postgres_allows_only_one_concurrent_first_writer(
        self,
        memory_database: MemoryDatabase,
    ) -> None:
        repositories = [
            await PostgresHotNoteRepository.connect(
                memory_database.dsn(role=memory_database.role)
                + " options='-c search_path=mcp_memory'"
            )
            for _ in range(2)
        ]
        identity = ActorIdentity(
            memory_database.tenant_id,
            memory_database.owner_id,
            memory_database.session_id,
            "member",
        )

        async def write(repository: PostgresHotNoteRepository, goal: str):
            return await HotNoteUseCase(
                repository, PostgresTaskAccessRepository(repository)
            ).update(identity, memory_database.session_id, 0, HotNoteContent(goal=goal))

        try:
            results = await asyncio.gather(
                write(repositories[0], "并行写入 A"),
                write(repositories[1], "并行写入 B"),
                return_exceptions=True,
            )
            assert len([item for item in results if not isinstance(item, Exception)]) == 1
            conflict = next(item for item in results if isinstance(item, Exception))
            assert isinstance(conflict, HotNoteConflict)
            assert (conflict.expected_version, conflict.actual_version) == (0, 1)
            current = await repositories[0].current(
                memory_database.tenant_id, memory_database.session_id
            )
            assert current is not None and current.version == 1
            assert (
                len(
                    await repositories[0].history(
                        memory_database.tenant_id, memory_database.session_id
                    )
                )
                == 1
            )
        finally:
            for repository in repositories:
                await repository.close()

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.storage.archive import InMemoryRawObjectStore
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive.model import ArchiveActor, ArchiveDraft
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.compaction.model import BackfillRequest
from runtime.app.compaction.rebuild import ProjectionRebuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction_migrations import PostgresProjectionMigrator
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.projection_store import PostgresProjectionRepository
from runtime.app.projection_tasks import ProjectionTaskConfig, ProjectionTaskRunner

RUNTIME_ROOT = Path(__file__).resolve().parents[1]
PROJECTION_TABLES = (
    "context_projection",
    "context_projection_slot",
    "context_projection_active",
    "context_compaction_circuit",
)


class PgTaskObjectStore:
    def __init__(self) -> None:
        self.inner = InMemoryRawObjectStore()

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        self.inner.put(key, data, content_type)

    async def get(self, key: str) -> bytes:
        return self.inner.get(key)

    async def promote(self, staging_key: str, final_key: str) -> None:
        self.inner.promote(staging_key, final_key)

    async def discard_staging(self, key: str) -> bool:
        self.inner.discard_staging(key)
        return True

    async def list_keys(self, prefix: str) -> list[str]:
        return self.inner.list_keys(prefix)


class PgMigrationEnvironment:
    def __init__(self) -> None:
        settings = Settings.from_env()
        base = settings.database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        self.settings = settings.__class__(
            database_url=base,
            redis_url=settings.redis_url,
            internal_jwt_secret=settings.internal_jwt_secret,
            llm=settings.llm,
        )
        self.cp_pool: AsyncConnectionPool | None = None
        self.archive_pool: AsyncConnectionPool | None = None

    async def start(self) -> None:
        self.cp_pool = AsyncConnectionPool(
            self.settings.conninfo("runtime_checkpoint"),
            open=False,
            kwargs={
                "autocommit": True,
                "row_factory": dict_row,
                "prepare_threshold": 0,
            },
        )
        self.archive_pool = AsyncConnectionPool(
            self.settings.conninfo("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await self.cp_pool.open()
        await self.archive_pool.open()

    async def close(self) -> None:
        if self.cp_pool is not None:
            await self.cp_pool.close()
        if self.archive_pool is not None:
            await self.archive_pool.close()


class PgMigrationFixtures:
    @pytest.fixture
    async def migration_env(self) -> AsyncIterator[PgMigrationEnvironment]:
        env = PgMigrationEnvironment()
        await env.start()
        try:
            yield env
        finally:
            await env.close()

    @staticmethod
    async def table_exists(pool: AsyncConnectionPool, table: str) -> bool:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT to_regclass(%s) AS reg",
                (f"runtime_checkpoint.{table}",),
            )
            row = await cursor.fetchone()
            assert row is not None
            return row["reg"] is not None

    @staticmethod
    async def index_exists(pool: AsyncConnectionPool, index_name: str) -> bool:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM pg_indexes WHERE schemaname = 'runtime_checkpoint' "
                "AND indexname = %s",
                (index_name,),
            )
            return await cursor.fetchone() is not None


_fixtures = PgMigrationFixtures()
migration_env = _fixtures.migration_env


class TestProjectionMigrationsPostgres:
    async def test_upgrade_rollback_and_runtime_setup_adoption(
        self, migration_env: PgMigrationEnvironment
    ) -> None:
        pool = migration_env.cp_pool
        assert pool is not None
        migrator = PostgresProjectionMigrator(pool)
        repo = PostgresProjectionRepository(pool)
        try:
            assert await migrator.migrate() == [1, 2]
            assert await migrator.migrate() == [1, 2]
            for table in PROJECTION_TABLES:
                assert await _fixtures.table_exists(pool, table) is True
            assert await _fixtures.index_exists(
                pool, "context_projection_thread_algo_seq_idx"
            ) is True

            assert await migrator.rollback(target=1) == [1]
            assert await _fixtures.index_exists(
                pool, "context_projection_thread_algo_seq_idx"
            ) is False
            assert await _fixtures.table_exists(pool, "context_projection") is True

            assert await migrator.migrate(target=2) == [1, 2]
            assert await _fixtures.index_exists(
                pool, "context_projection_thread_algo_seq_idx"
            ) is True

            assert await migrator.rollback(target=0) == []
            for table in PROJECTION_TABLES:
                assert await _fixtures.table_exists(pool, table) is False
            assert await migrator.applied_versions() == []

            # Runtime startup setup() re-applies migrations through the same path.
            await repo.setup()
            await repo.setup()
            for table in PROJECTION_TABLES:
                assert await _fixtures.table_exists(pool, table) is True
            assert await migrator.applied_versions() == [1, 2]

            with pytest.raises(ValueError):
                await migrator.migrate(target=99)
            with pytest.raises(ValueError):
                await migrator.rollback(target=99)
        finally:
            await migrator.migrate()

    async def test_controlled_postgres_backfill_and_task_runner_and_cli(
        self, migration_env: PgMigrationEnvironment
    ) -> None:
        pool = migration_env.cp_pool
        archive_pool = migration_env.archive_pool
        assert pool is not None and archive_pool is not None
        migrator = PostgresProjectionMigrator(pool)
        await migrator.migrate()
        objects = PgTaskObjectStore()
        recorder = PostgresArchiveRecorder(archive_pool, objects)
        repo = PostgresProjectionRepository(pool)
        await repo.setup()

        session_id = uuid4()
        thread_id = str(session_id)
        tenant_id = uuid4()
        user_id = uuid4()
        actor = ArchiveActor(
            tenant_id=str(tenant_id),
            user_id=str(user_id),
            session_id=str(session_id),
            run_id="run-pg-backfill",
        )
        kinds = ("user.input", "model.response")
        for index in range(12):
            role_type = "human" if index % 2 == 0 else "ai"
            message_id = f"pgbf-{index}"
            raw_message: dict[str, Any]
            if role_type == "human":
                raw_message = {
                    "type": "human",
                    "content": f"第{index}轮实验参数记录：" + "溶" * 120,
                    "id": message_id,
                }
                payload = {"message": raw_message}
            else:
                raw_message = {
                    "type": "ai",
                    "content": f"第{index}轮分析结论：" + "果" * 120,
                    "id": message_id,
                }
                payload = raw_message
            await recorder.append(
                ArchiveDraft.create(
                    actor=actor,
                    kind=kinds[index % 2],
                    payload=payload,
                    correlation_id=f"corr-{index}",
                )
            )

        archive_before = await recorder.list_records(session_id)
        sequences = [record.sequence for record in archive_before]
        start_seq, end_seq = sequences[0], sequences[4]
        budget = ContextBudget(max_tokens=4000)
        rebuilder = ProjectionRebuilder(
            repository=repo,
            archive=recorder,
            registry=AlgorithmRegistry.default(budget),
        )

        dry_batch = await rebuilder.backfill(
            BackfillRequest(
                session_id=session_id,
                thread_id=thread_id,
                ranges=((start_seq, end_seq),),
                dry_run=True,
            )
        )
        assert dry_batch.dry_run is True
        assert len(dry_batch.results) == 1
        assert dry_batch.results[0].dry_run is True
        assert dry_batch.results[0].inserted is False
        projected_id = dry_batch.results[0].projection.projection_id
        assert await repo.get_projection(projected_id) is None
        assert await repo.get_active(thread_id) is None

        first = await rebuilder.backfill(
            BackfillRequest(
                session_id=session_id,
                thread_id=thread_id,
                ranges=((start_seq, end_seq),),
            )
        )
        assert first.dry_run is False
        assert first.results[0].inserted is True
        assert first.results[0].projection.projection_id == projected_id
        assert await repo.get_projection(projected_id) is not None
        assert await repo.get_active(thread_id) is None

        second = await rebuilder.backfill(
            BackfillRequest(
                session_id=session_id,
                thread_id=thread_id,
                ranges=((start_seq, end_seq),),
            )
        )
        assert second.results[0].inserted is False
        assert second.results[0].projection.projection_id == projected_id

        runner = ProjectionTaskRunner(migration_env.settings, objects=objects)
        summary = await runner.run_backfill(
            ProjectionTaskConfig.from_env(
                "backfill",
                {
                    "SESSION_ID": str(session_id),
                    "RANGES": f"{start_seq}:{end_seq}",
                    "DRY_RUN": "true",
                },
            )
        )
        assert summary["dry_run"] is True
        assert summary["results"][0]["projection_id"] == str(projected_id)
        assert await repo.get_active(thread_id) is None

        applied_summary = await runner.run_migrate(
            ProjectionTaskConfig.from_env("migrate", {})
        )
        assert applied_summary["applied_versions"] == [1, 2]

        env = dict(os.environ)
        env["DATABASE_URL"] = migration_env.settings.database_url
        cli = subprocess.run(
            [sys.executable, "-m", "runtime.app.projection_tasks", "migrate"],
            cwd=RUNTIME_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        cli_payload = json.loads(cli.stdout.strip().splitlines()[-1])
        assert cli_payload["applied_versions"] == [1, 2]

        archive_after = await recorder.list_records(session_id)
        assert [r.id for r in archive_after] == [r.id for r in archive_before]
        assert await repo.get_projection(UUID(str(projected_id))) is not None

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from numerics.adapter.db.postgres import PostgresRunRepository
from numerics.adapter.solver.pool import WorkerPoolSolverBackend
from numerics.application.solving.model import (
    EffectiveResources,
    JobSnapshot,
    NumericalRun,
    RunStatus,
    SolverJobSpec,
)
from pg_support import TempDatabaseInfo, fixture_factory


class NumericalRunBuilder:
    def build(
        self,
        *,
        tenant_id: str | None = None,
        session_id: str | None = None,
        operation_id: str | None = None,
        detached: bool = False,
        walltime_seconds: int = 600,
    ) -> NumericalRun:
        now = datetime.now(UTC)
        return NumericalRun(
            id=str(uuid4()),
            operation_id=operation_id or f"op-{uuid4().hex[:12]}",
            tenant_id=tenant_id or str(uuid4()),
            session_id=session_id or str(uuid4()),
            user_id=str(uuid4()),
            actor_kind="main_assistant",
            actor_id="main",
            tool_call_id=f"tc-{uuid4().hex[:8]}",
            code="import json\nopen('result.json','w').write('{\"metrics\":{\"x\":1}}')",
            code_sha256="a" * 64,
            params={"x": 1},
            params_sha256="b" * 64,
            request_hash=uuid4().hex + uuid4().hex,
            requested_resources={},
            resources=EffectiveResources(
                cpus=1.0, memory_mb=1024, walltime_seconds=walltime_seconds
            ),
            walltime_seconds=walltime_seconds,
            detached=detached,
            image_digest="sha256:test",
            environment_lock_hash="c" * 64,
            created_at=now,
            updated_at=now,
        )


builder = NumericalRunBuilder()




class TestNumericalRunMigration:
    @pytest.fixture
    def migrated_db(self) -> Iterator[TempDatabaseInfo]:
        with fixture_factory.migrated_database() as info:
            yield info

    @pytest.fixture
    async def repository(self, migrated_db: TempDatabaseInfo) -> Iterator[PostgresRunRepository]:
        repo = PostgresRunRepository(migrated_db.owner_url)
        await repo.open()
        try:
            yield repo
        finally:
            await repo.close()

    def test_columns_check_constraints_and_no_session_foreign_keys(
        self, migrated_db: TempDatabaseInfo
    ) -> None:
        versions = []
        with psycopg.connect(migrated_db.superuser_url) as conn:
            versions = conn.execute(
                "SELECT version_num FROM mcp_numerics.alembic_version"
            ).fetchall()
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='mcp_numerics' AND table_name='numerical_run'"
                ).fetchall()
            }
            fks = conn.execute(
                "SELECT count(*) FROM pg_constraint WHERE conrelid = "
                "'mcp_numerics.numerical_run'::regclass AND contype = 'f'"
            ).fetchone()[0]
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname='mcp_numerics' "
                    "AND tablename='numerical_run'"
                ).fetchall()
            }
        assert versions == [("0002_numerical_run",)]
        expected_columns = {
            "id",
            "result_kind",
            "operation_id",
            "tenant_id",
            "session_id",
            "user_id",
            "actor_kind",
            "actor_id",
            "tool_call_id",
            "code",
            "code_sha256",
            "params",
            "params_sha256",
            "request_hash",
            "requested_resources",
            "resources",
            "walltime_seconds",
            "run_status",
            "detached",
            "solver_backend",
            "worker_id",
            "lease_id",
            "lease_expires_at",
            "heartbeat_at",
            "image_digest",
            "environment_lock_hash",
            "exit_code",
            "error_kind",
            "error_message",
            "result",
            "result_sha256",
            "result_truncated",
            "metrics",
            "stdout",
            "stdout_truncated",
            "stdout_sha256",
            "stderr",
            "stderr_truncated",
            "stderr_sha256",
            "stdout_ref",
            "stderr_ref",
            "started_at",
            "finished_at",
            "duration_ms",
            "completion_event_id",
            "completion_delivered_at",
            "delivery_attempts",
            "next_delivery_at",
            "last_delivery_error",
            "created_at",
            "updated_at",
        }
        assert expected_columns <= columns
        assert fks == 0
        assert "numerical_run_pending_delivery_idx" in indexes
        assert "numerical_run_queue_idx" in indexes
        assert "numerical_run_lease_idx" in indexes

        for valid in ("queued", "running", "succeeded", "failed", "timeout"):
            with psycopg.connect(migrated_db.owner_url) as conn:
                conn.execute(
                    "INSERT INTO mcp_numerics.numerical_run "
                    "(id, operation_id, tenant_id, session_id, user_id, actor_kind, actor_id, "
                    "tool_call_id, code, code_sha256, params, params_sha256, request_hash, "
                    "walltime_seconds, run_status) VALUES "
                    "(%s,%s,%s,%s,%s,'main_assistant','main','tc','x',%s,'{}',%s,%s,600,%s)",
                    (
                        str(uuid4()),
                        f"op-{uuid4().hex}",
                        str(uuid4()),
                        str(uuid4()),
                        str(uuid4()),
                        "a" * 64,
                        "b" * 64,
                        "c" * 64,
                        valid,
                    ),
                )
                conn.rollback()

        with psycopg.connect(migrated_db.owner_url) as conn:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "INSERT INTO mcp_numerics.numerical_run "
                    "(id, operation_id, tenant_id, session_id, user_id, actor_kind, actor_id, "
                    "tool_call_id, code, code_sha256, params, params_sha256, request_hash, "
                    "walltime_seconds, run_status) VALUES "
                    "(%s,'op-bad','t','s','u','main_assistant','main','tc','x',%s,'{}',%s,%s,600,'cancelled')",
                    (str(uuid4()), "a" * 64, "b" * 64, "c" * 64),
                )
            conn.rollback()

    def test_numerics_role_cannot_select_session_tables_and_survives_session_delete(
        self, migrated_db: TempDatabaseInfo
    ) -> None:
        with psycopg.connect(migrated_db.owner_url) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT count(*) FROM session.tool_call").fetchall()
            conn.rollback()
            conn.execute("CREATE TEMP TABLE _probe_ok (x int)")
            conn.execute("DROP TABLE _probe_ok")

        with psycopg.connect(migrated_db.superuser_url, autocommit=True) as conn:
            conn.execute(
                "CREATE TABLE session.session (id uuid PRIMARY KEY, tenant_id text)"
            )
            session_id = str(uuid4())
            conn.execute(
                "INSERT INTO session.session (id, tenant_id) VALUES (%s, 't1')",
                (session_id,),
            )
            conn.execute(
                "INSERT INTO mcp_numerics.numerical_run "
                "(id, operation_id, tenant_id, session_id, user_id, actor_kind, actor_id, "
                "tool_call_id, code, code_sha256, params, params_sha256, request_hash, "
                "walltime_seconds) VALUES "
                "(%s, 'op-keep', 't1', %s, 'u1', 'main_assistant', 'main', 'tc-keep', "
                "'print(1)', %s, '{}', %s, %s, 600)",
                (str(uuid4()), session_id, "a" * 64, "b" * 64, "c" * 64),
            )
            conn.execute("DELETE FROM session.session WHERE id = %s", (session_id,))
            remaining = conn.execute(
                "SELECT count(*) FROM mcp_numerics.numerical_run "
                "WHERE operation_id = 'op-keep'"
            ).fetchone()[0]
        assert remaining == 1

    def test_downgrade_base_removes_table_but_keeps_schema(
        self, migrated_db: TempDatabaseInfo
    ) -> None:
        down = fixture_factory._alembic.run(migrated_db, "downgrade", "base")
        assert down.returncode == 0, down.stderr
        with psycopg.connect(migrated_db.superuser_url) as conn:
            exists = conn.execute(
                "SELECT to_regclass('mcp_numerics.numerical_run')"
            ).fetchone()[0]
            schema = conn.execute(
                "SELECT count(*) FROM information_schema.schemata "
                "WHERE schema_name = 'mcp_numerics'"
            ).fetchone()[0]
        assert exists is None
        assert schema == 1
        up = fixture_factory._alembic.run(migrated_db, "upgrade", "head")
        assert up.returncode == 0, up.stderr


class TestPostgresRunRepository:
    @pytest.fixture
    def migrated_db(self) -> Iterator[TempDatabaseInfo]:
        with fixture_factory.migrated_database() as info:
            yield info

    @pytest.fixture
    async def repository(self, migrated_db: TempDatabaseInfo) -> Iterator[PostgresRunRepository]:
        repo = PostgresRunRepository(migrated_db.owner_url)
        await repo.open()
        try:
            yield repo
        finally:
            await repo.close()

    async def test_idempotent_insert_and_request_hash_distinguished(
        self, repository: PostgresRunRepository
    ) -> None:
        tenant_id = str(uuid4())
        candidate = builder.build(tenant_id=tenant_id, operation_id="op-idem")
        first, created_first = await repository.insert_idempotent(candidate)
        second, created_second = await repository.insert_idempotent(
            builder.build(tenant_id=tenant_id, operation_id="op-idem")
        )
        other_tenant, created_other_tenant = await repository.insert_idempotent(
            builder.build(operation_id="op-idem")
        )
        assert created_first is True
        assert created_second is False
        assert created_other_tenant is True
        assert other_tenant.id != first.id
        assert first.id == second.id
        assert first.params_sha256 == candidate.params_sha256
        assert second.request_hash == candidate.request_hash

    async def test_claim_heartbeat_and_one_active_job_per_worker(
        self, repository: PostgresRunRepository
    ) -> None:
        now = datetime.now(UTC)
        first_row = builder.build()
        second_row = builder.build()
        await repository.insert_idempotent(first_row)
        await repository.insert_idempotent(second_row)

        claimed = await repository.claim_next("w-1", 30.0, now)
        assert claimed is not None and claimed.id == first_row.id
        assert claimed.run_status == RunStatus.RUNNING
        assert claimed.lease.lease_id is not None
        assert claimed.lease.lease_expires_at is not None
        assert claimed.lease.lease_expires_at > now
        # Same worker cannot claim a second concurrent job.
        assert await repository.claim_next("w-1", 30.0, now) is None

        # Another worker can claim the next queued row.
        other = await repository.claim_next("w-2", 30.0, now)
        assert other is not None and other.id == second_row.id

        extended = await repository.heartbeat(
            claimed.id, claimed.lease.lease_id or "", "w-1", 60.0, now
        )
        assert extended is not None and extended > claimed.lease.lease_expires_at
        assert (
            await repository.heartbeat(claimed.id, "wrong-lease", "w-1", 60.0, now)
            is None
        )

    async def test_detach_race_never_creates_delivery_for_sync_completed_row(
        self, repository: PostgresRunRepository
    ) -> None:
        now = datetime.now(UTC)
        sync_row = builder.build(detached=False)
        await repository.insert_idempotent(sync_row)
        claimed = await repository.claim_next("w-sync", 30.0, now)
        assert claimed is not None
        snapshot = JobSnapshot(
            job_id=claimed.id,
            run_id=claimed.id,
            run_status=RunStatus.SUCCEEDED,
            exit_code=0,
            metrics={"value": 42.0},
            result={"metrics": {"value": 42.0}},
            started_at=now,
            finished_at=now + timedelta(milliseconds=10),
        )
        completed, outcome = await repository.complete_from_worker(
            claimed.id, claimed.lease.lease_id or "", "w-sync", snapshot, now + timedelta(seconds=1)
        )
        assert outcome == "applied" and completed is not None
        # Foreground timeout arrived slightly after completion: detach sees terminal.
        after_detach = await repository.mark_detached(
            sync_row.id, now + timedelta(seconds=2)
        )
        assert after_detach is not None
        assert after_detach.detached is False
        assert after_detach.completion_event_id is None
        assert after_detach.completion_delivered_at is None
        assert after_detach.next_delivery_at is None

    async def test_detached_completion_sets_fixed_event_and_reaper_blocks_late_success(
        self, repository: PostgresRunRepository
    ) -> None:
        now = datetime.now(UTC)
        detached_row = builder.build(detached=True)
        await repository.insert_idempotent(detached_row)
        claimed = await repository.claim_next("w-crash", 10.0, now)
        assert claimed is not None

        expired_now = now + timedelta(seconds=11)
        reaped = await repository.reconcile_leases(expired_now)
        assert len(reaped) == 1
        reaped_row = reaped[0]
        assert reaped_row.run_status == RunStatus.FAILED
        assert reaped_row.outcome.error_kind == "worker_lost"
        assert reaped_row.completion_event_id is not None
        assert reaped_row.next_delivery_at is not None

        # Late worker report with the old lease must never overwrite failure to success.
        late_snapshot = JobSnapshot(
            job_id=claimed.id,
            run_id=claimed.id,
            run_status=RunStatus.SUCCEEDED,
            exit_code=0,
            metrics={"root": 1.0},
            result={"metrics": {"root": 1.0}},
            started_at=now,
            finished_at=expired_now + timedelta(seconds=1),
        )
        unchanged, late_outcome = await repository.complete_from_worker(
            claimed.id,
            claimed.lease.lease_id or "",
            "w-crash",
            late_snapshot,
            expired_now + timedelta(seconds=1),
        )
        assert late_outcome == "lease_lost"
        assert unchanged is not None
        assert unchanged.run_status == RunStatus.FAILED
        assert unchanged.outcome.error_kind == "worker_lost"

        # Restart reconciliation preserves fixed completion_event_id on already-failed row.
        re_reconciled = await repository.reconcile_leases(expired_now + timedelta(minutes=5))
        assert re_reconciled == []
        persisted = await repository.get_by_id(claimed.id)
        assert persisted is not None
        assert persisted.completion_event_id == reaped_row.completion_event_id

    async def test_reconcile_marks_missing_lease_interrupted_and_spares_queued(
        self,
        repository: PostgresRunRepository,
        migrated_db: TempDatabaseInfo,
    ) -> None:
        now = datetime.now(UTC)
        no_lease_row = builder.build(detached=True)
        valid_row = builder.build()
        queued_row = builder.build()
        for row in (no_lease_row, valid_row, queued_row):
            await repository.insert_idempotent(row)
        claimed_missing = await repository.claim_next("w-nolease", 30.0, now)
        assert claimed_missing is not None and claimed_missing.id == no_lease_row.id
        with psycopg.connect(migrated_db.owner_url) as conn:
            conn.execute(
                "UPDATE mcp_numerics.numerical_run SET lease_expires_at = NULL, lease_id = NULL "
                "WHERE id = %s",
                (claimed_missing.id,),
            )
            conn.commit()
        valid_claim = await repository.claim_next("w-valid", 60.0, now)
        assert valid_claim is not None and valid_claim.id == valid_row.id

        reaped = await repository.reconcile_leases(now + timedelta(seconds=1))
        assert [r.id for r in reaped] == [claimed_missing.id]
        assert reaped[0].run_status == RunStatus.FAILED
        assert reaped[0].outcome.error_kind == "interrupted"
        assert reaped[0].completion_event_id is not None
        assert (await repository.get_by_id(queued_row.id)).run_status == RunStatus.QUEUED
        assert (await repository.get_by_id(valid_row.id)).run_status == RunStatus.RUNNING

    async def test_scoped_lookup_and_delivery_backoff_and_ack(
        self, repository: PostgresRunRepository
    ) -> None:
        now = datetime.now(UTC)
        row = builder.build(detached=True)
        await repository.insert_idempotent(row)
        assert await repository.get_scoped(row.id, row.tenant_id, row.session_id) is not None
        assert await repository.get_scoped(row.id, str(uuid4()), row.session_id) is None
        assert await repository.get_scoped(row.id, row.tenant_id, str(uuid4())) is None
        assert await repository.get_scoped(row.id, row.tenant_id, row.session_id) is not None

        # Sync running row has no delivery obligation.
        sync_row = builder.build(detached=False)
        await repository.insert_idempotent(sync_row)
        due_initial = await repository.due_deliveries(now, 50)
        assert due_initial == []

        # Make detached row terminal with detached=True to register delivery.
        claimed = await repository.claim_next("w-deliver", 30.0, now)
        assert claimed is not None and claimed.id == row.id
        snapshot = JobSnapshot(
            job_id=row.id,
            run_id=row.id,
            run_status=RunStatus.TIMEOUT,
            exit_code=-9,
            error_kind="timeout",
            error_message="正式计算超过硬墙钟时间上限，已被强制终止",
            started_at=now,
            finished_at=now + timedelta(seconds=2),
            duration_ms=2000,
        )
        terminal, outcome = await repository.complete_from_worker(
            row.id, claimed.lease.lease_id or "", "w-deliver", snapshot, now + timedelta(seconds=2)
        )
        assert outcome == "applied" and terminal is not None
        assert terminal.run_status == RunStatus.TIMEOUT
        assert terminal.completion_event_id is not None

        due = await repository.due_deliveries(now + timedelta(seconds=2), 50)
        assert [item.id for item in due] == [row.id]
        # Future retry time is excluded.
        future = now + timedelta(minutes=5)
        await repository.mark_delivery_failed(
            row.id,
            terminal.completion_event_id or "",
            1,
            future,
            "connection refused",
        )
        assert await repository.due_deliveries(now + timedelta(seconds=3), 50) == []
        after_future = await repository.due_deliveries(future + timedelta(seconds=1), 50)
        assert len(after_future) == 1
        assert after_future[0].delivery_attempts == 1
        assert after_future[0].last_delivery_error == "connection refused"

        delivered = await repository.mark_delivery_delivered(
            row.id, terminal.completion_event_id or "", future + timedelta(seconds=2)
        )
        assert delivered is True
        assert (
            await repository.mark_delivery_delivered(
                row.id, terminal.completion_event_id or "", future + timedelta(seconds=3)
            )
            is False
        )
        assert await repository.due_deliveries(future + timedelta(hours=1), 50) == []


class TestWorkerPoolSolverBackend:
    @pytest.fixture
    def migrated_db(self) -> Iterator[TempDatabaseInfo]:
        with fixture_factory.migrated_database() as info:
            yield info

    @pytest.fixture
    async def repository(self, migrated_db: TempDatabaseInfo) -> Iterator[PostgresRunRepository]:
        repo = PostgresRunRepository(migrated_db.owner_url)
        await repo.open()
        try:
            yield repo
        finally:
            await repo.close()

    async def test_worker_pool_implements_solver_backend_protocol(
        self, repository: PostgresRunRepository
    ) -> None:
        backend = WorkerPoolSolverBackend(repository)
        now = datetime.now(UTC)
        row = builder.build()
        spec = SolverJobSpec(
            job_id=row.id,
            run_id=row.id,
            code=row.code,
            params=row.params,
            resources=row.resources,
            image_digest="sha256:test",
            environment_lock_hash=row.environment_lock_hash,
            tenant_id=row.tenant_id,
            session_id=row.session_id,
            user_id=row.user_id,
            operation_id=row.operation_id,
            tool_call_id=row.tool_call_id,
            request_hash=row.request_hash,
            code_sha256=row.code_sha256,
            params_sha256=row.params_sha256,
        )
        handle = await backend.submit_job(spec)
        assert handle.job_id == row.id and handle.run_id == row.id
        snapshot = await backend.get_job(row.id)
        assert snapshot.run_status == RunStatus.QUEUED

        claimed = await repository.claim_next("w-pool", 30.0, now)
        assert claimed is not None
        running = await backend.get_job(row.id)
        assert running.run_status == RunStatus.RUNNING

        await backend.cancel_job(row.id)
        cancelled = await backend.get_job(row.id)
        assert cancelled.run_status == RunStatus.FAILED
        assert cancelled.error_kind == "interrupted"

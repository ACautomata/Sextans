from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import jwt
import psycopg
import pytest
from adapter.db.archive.models import RawArchiveRecord
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import TeamTask as TeamTaskRow
from adapter.db.session.models import ToolCall as ToolCallRow
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from drf_spectacular.generators import SchemaGenerator
from psycopg_pool import AsyncConnectionPool
from rest_framework.test import APIClient
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.rules import NumericalTeamTaskCompletionRule
from runtime.app.review_records import (
    PostgresFormalSolveRecordSource,
    PostgresTeamTaskReviewSource,
)
from test_collaboration_api import make_task

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestTeamTaskRequiresNumericalApi:
    def internal(self, task_id, tenant_id, user_id):
        token = jwt.encode(
            {
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "request_id": "team-task-numerical-test",
                "scope": "mcp:collaboration",
                "actor_kind": "main_assistant",
                "actor_id": "main",
                "role": "member",
                "allowed_tools": ["create_team_task", "update_team_task"],
                "session_id": str(task_id),
                "exp": 4_000_000_000,
            },
            settings.INTERNAL_JWT_SECRET,
            algorithm="HS256",
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_list_and_patch_immutability(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        client = self.internal(task_id, tenant_id, user_id)
        collection_url = f"/internal/research-tasks/{task_id}/team-tasks"

        created_num = client.post(
            collection_url,
            {
                "title": "求解吸附自由能",
                "detail": "正式数值计算任务",
                "assignee_actor_id": "main",
                "requires_numerical": True,
                "idempotency_key": "num-create-1",
            },
            format="json",
        )
        assert created_num.status_code == 202, created_num.content
        num_task = created_num.json()["task"]
        assert num_task["requires_numerical"] is True

        created_plain = client.post(
            collection_url,
            {
                "title": "整理背景文献",
                "assignee_actor_id": "main",
                "idempotency_key": "plain-create-1",
            },
            format="json",
        )
        assert created_plain.status_code == 202, created_plain.content
        plain_task = created_plain.json()["task"]
        assert plain_task["requires_numerical"] is False

        listed = client.get(collection_url)
        assert listed.status_code == 200
        by_id = {item["id"]: item for item in listed.json()["tasks"]}
        assert by_id[num_task["id"]]["requires_numerical"] is True
        assert by_id[plain_task["id"]]["requires_numerical"] is False

        patch_to_false = client.patch(
            f"{collection_url}/{num_task['id']}",
            {"expected_version": 1, "status": "executing", "requires_numerical": False},
            format="json",
        )
        assert patch_to_false.status_code == 400
        patch_plain_to_true = client.patch(
            f"{collection_url}/{plain_task['id']}",
            {"expected_version": 1, "status": "executing", "requires_numerical": True},
            format="json",
        )
        assert patch_plain_to_true.status_code == 400

        row_num = TeamTaskRow.objects.using("session").get(id=num_task["id"])
        row_plain = TeamTaskRow.objects.using("session").get(id=plain_task["id"])
        assert row_num.requires_numerical is True
        assert row_num.version == 1
        assert row_num.status == num_task["status"]
        assert row_plain.requires_numerical is False

        after = client.get(collection_url)
        assert after.status_code == 200
        after_by_id = {item["id"]: item for item in after.json()["tasks"]}
        assert after_by_id[num_task["id"]]["requires_numerical"] is True
        assert after_by_id[plain_task["id"]]["requires_numerical"] is False

    def test_openapi_team_task_schema_exposes_boolean_field(self) -> None:
        schema = SchemaGenerator().get_schema(public=True)
        props = schema["components"]["schemas"]["TeamTask"]["properties"]
        assert props["requires_numerical"]["type"] == "boolean"


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
class TestTeamTaskMigration0033:
    def test_0033_depends_on_0032_and_up_down_grants_select(self) -> None:
        admin_dsn = (
            f"host={settings.DATABASES['session']['HOST']} "
            f"port={settings.DATABASES['session']['PORT']} "
            f"user={settings.DATABASES['session']['USER']} "
            f"password={settings.DATABASES['session']['PASSWORD']} dbname=postgres"
        )
        created_role = False
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime'"
            ).fetchone()
            if exists is None:
                conn.execute("CREATE ROLE agent_runtime NOLOGIN")
                created_role = True

        db = settings.DATABASES["session"]
        db_dsn = (
            f"host={db['HOST']} port={db['PORT']} user={db['USER']} "
            f"password={db['PASSWORD']} dbname={db['NAME']}"
        )

        def privilege() -> bool:
            with psycopg.connect(db_dsn) as conn:
                row = conn.execute(
                    "SELECT has_table_privilege(%s, 'session.team_task', 'SELECT')",
                    ("agent_runtime",),
                ).fetchone()
                return bool(row and row[0])

        def column_exists() -> bool:
            with psycopg.connect(db_dsn) as conn:
                row = conn.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = 'session' AND table_name = 'team_task' "
                    "AND column_name = 'requires_numerical'"
                ).fetchone()
                return row is not None

        leaf = connections["session"]
        try:
            connections.close_all()
            leaf = connections["session"]
            executor = MigrationExecutor(leaf)
            target = ("session_db", "0033_team_task_requires_numerical")
            previous = ("session_db", "0032_experiment_planning_report_type")
            assert target in executor.loader.graph.nodes
            assert previous in executor.loader.graph.nodes[target].dependencies

            # conftest 已在创建角色前执行过 migrate；先回退到 0032 确保 0033 的 GRANT 真正重放。
            executor.migrate([previous])
            executor = MigrationExecutor(connections["session"])
            executor.migrate([target])
            assert column_exists() is True
            assert privilege() is True

            reverse_executor = MigrationExecutor(connections["session"])
            reverse_executor.migrate([previous])
            assert column_exists() is False
            assert privilege() is False

            forward_executor = MigrationExecutor(connections["session"])
            forward_executor.migrate([target])
            assert column_exists() is True
            assert privilege() is True

            call_command("makemigrations", "session_db", dry_run=True, check=True, verbosity=0)
        finally:
            connections.close_all()
            restore_executor = MigrationExecutor(connections["session"])
            restore_executor.migrate(
                [
                    ("session_db", "0033_team_task_requires_numerical"),
                ]
            )
            connections.close_all()
            if created_role:
                with psycopg.connect(admin_dsn, autocommit=True) as conn:
                    conn.execute(
                        "REVOKE ALL ON session.team_task FROM agent_runtime"
                    )
                    conn.execute(
                        "REVOKE ALL ON SCHEMA session FROM agent_runtime"
                    )
                    conn.execute("DROP ROLE IF EXISTS agent_runtime")

    def test_initdb_least_privilege_sql_grants_team_task_select(self) -> None:
        sql_text = (
            REPO_ROOT / "deploy/compose/initdb/02-runtime-least-privilege.sql"
        ).read_text()
        assert "session.team_task" in sql_text
        compact = " ".join(sql_text.split())
        assert "GRANT SELECT ON session.team_task TO agent_runtime" in compact


@pytest.mark.django_db(databases=["default", "session"])
class TestNumericalTeamTaskEvidenceRefs:
    def internal(self, task_id, tenant_id, user_id):
        token = jwt.encode(
            {
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "request_id": "team-task-evidence-test",
                "scope": "mcp:collaboration",
                "actor_kind": "main_assistant",
                "actor_id": "main",
                "role": "member",
                "allowed_tools": ["create_team_task", "update_team_task"],
                "session_id": str(task_id),
                "exp": 4_000_000_000,
            },
            settings.INTERNAL_JWT_SECRET,
            algorithm="HS256",
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def seed_session(self, tenant_id, user_id) -> SessionRow:
        now = datetime.now(UTC)
        return SessionRow.objects.using("session").create(
            id=uuid4(),
            tenant_id=tenant_id,
            user_id=user_id,
            kind="research_task",
            status="active",
            created_at=now,
            updated_at=now,
        )

    def seed_call(
        self,
        session_id,
        tenant_id,
        *,
        tool_call_id: str,
        tool_name: str = "solve_model",
        mcp_server: str = "numerics",
        status: str = "success",
        review_result: str | None = "allow",
        run_status: str = "succeeded",
        run_id: str = "run-evidence",
    ) -> None:
        ToolCallRow.objects.using("session").create(
            session_id=session_id,
            tenant_id=tenant_id,
            tool_call_id=tool_call_id,
            mcp_server=mcp_server,
            tool_name=tool_name,
            input={"params": {}},
            output={"run_status": run_status, "run_id": run_id},
            status=status,
            review_result=review_result,
            created_at=datetime.now(UTC),
        )

    def seed_report(
        self, session_id, tenant_id, *, validation_state: str = "verified"
    ) -> ArtifactRow:
        now = datetime.now(UTC)
        return ArtifactRow.objects.using("session").create(
            session_id=session_id,
            tenant_id=tenant_id,
            artifact_type="experiment_planning_report",
            title="已核验实验规划报告",
            validation_state=validation_state,
            status="approved",
            created_at=now,
        )

    def seed_raw_record(self, session_id, tenant_id, user_id) -> RawArchiveRecord:
        now = datetime.now(UTC)
        return RawArchiveRecord.objects.using("session").create(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            run_id="run-raw-evidence",
            sequence=1,
            kind="agent.message",
            payload_text="raw evidence",
            sha256="b" * 64,
            byte_length=12,
            complete=True,
            integrity="complete",
            staged_at=now,
            completed_at=now,
            created_at=now,
        )

    def create_task(
        self, client: APIClient, task_id, title: str, *, numerical: bool
    ) -> dict:
        response = client.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": title,
                "assignee_actor_id": "main",
                "requires_numerical": numerical,
                "idempotency_key": f"idem-{uuid4().hex[:12]}",
            },
            format="json",
        )
        assert response.status_code == 202, response.content
        return response.json()["task"]

    def patch_task(
        self,
        client: APIClient,
        task_id,
        task: dict,
        refs: list[str],
        status: str = "completed",
    ):
        return client.patch(
            f"/internal/research-tasks/{task_id}/team-tasks/{task['id']}",
            {
                "expected_version": task["version"],
                "status": status,
                "record_refs": refs,
            },
            format="json",
        )

    async def gate_check_async(
        self, tenant_id, session_id, task_id: str, refs: list[str]
    ):
        db = settings.DATABASES["session"]
        dsn = (
            f"host={db['HOST']} port={db['PORT']} user={db['USER']} "
            f"password={db['PASSWORD']} dbname={db['NAME']}"
        )
        pool = AsyncConnectionPool(conninfo=dsn, min_size=1, max_size=2, open=False)
        await pool.open()
        try:
            solve = await PostgresFormalSolveRecordSource(pool).fetch_solve_records(
                str(tenant_id), str(session_id)
            )
            team = await PostgresTeamTaskReviewSource(pool).fetch_team_task_evidence(
                str(tenant_id), str(session_id)
            )
        finally:
            await pool.close()
        args = {"task_id": task_id, "status": "completed", "record_refs": refs}
        context = ReviewContext(
            tenant_id=str(tenant_id),
            user_id=str(uuid4()),
            session_id=str(session_id),
            now=datetime.now(UTC),
            active_skills=(),
            batch_tool_calls=(
                {
                    "tool_call_id": "tc-upd",
                    "tool_name": "update_team_task",
                    "args": args,
                },
            ),
            confirmed_solve_runs=solve.confirmed_runs,
            in_flight_solve_tool_call_ids=solve.in_flight_tool_call_ids,
            solve_records_loaded=True,
            team_tasks=team.team_tasks,
            team_tasks_loaded=True,
            verified_planning_report_ids=team.verified_report_ids,
        )
        return NumericalTeamTaskCompletionRule().check(
            ReviewRequest("tc-upd", "update_team_task", args), context
        )

    def test_gate_accepted_evidence_is_accepted_by_patch(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        other_session = self.seed_session(tenant_id, user_id)
        client = self.internal(task_id, tenant_id, user_id)

        uuid_tc = str(uuid4())
        uuid_run = str(uuid4())
        self.seed_call(
            task_id,
            tenant_id,
            tool_call_id="tc-formal-alpha",
            run_id="run-formal-alpha",
        )
        self.seed_call(task_id, tenant_id, tool_call_id=uuid_tc, run_id=uuid_run)
        report_other_session = self.seed_report(
            other_session.id, tenant_id, validation_state="verified"
        )
        raw_record = self.seed_raw_record(task_id, tenant_id, user_id)

        evidence_sets = [
            ["tc-formal-alpha"],
            ["run-formal-alpha"],
            [uuid_tc],
            [uuid_run],
            [str(report_other_session.id)],
            ["tc-formal-alpha", str(report_other_session.id), f"raw:{raw_record.id}"],
            [str(raw_record.id)],
        ]
        for index, refs in enumerate(evidence_sets):
            task = self.create_task(
                client, task_id, f"数值任务{index}", numerical=True
            )
            violation = asyncio.run(
                self.gate_check_async(tenant_id, task_id, task["id"], refs)
            )
            assert violation is None, (refs, violation)
            response = self.patch_task(client, task_id, task, refs)
            assert response.status_code == 200, (refs, response.content)
            body = response.json()["task"]
            assert body["status"] == "completed"
            assert set(body["record_refs"]) == set(refs)

    def test_numerical_patch_still_rejects_unverified_or_cross_scope_refs(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        other_session = self.seed_session(tenant_id, user_id)
        foreign_task_id, foreign_tenant, foreign_user, _ = make_task()
        client = self.internal(task_id, tenant_id, user_id)

        self.seed_call(
            task_id,
            tenant_id,
            tool_call_id="tc-bash-draft",
            tool_name="Bash",
            mcp_server="sandbox-bash",
        )
        self.seed_call(
            task_id,
            tenant_id,
            tool_call_id="tc-solve-failed",
            status="error",
            review_result="allow",
            run_status="failed",
            run_id="run-failed",
        )
        self.seed_call(
            task_id,
            tenant_id,
            tool_call_id="tc-solve-pending",
            status="pending",
            review_result="allow",
            run_status="running",
            run_id="run-pending",
        )
        self.seed_call(
            task_id,
            tenant_id,
            tool_call_id="tc-solve-denied",
            review_result="deny",
            status="error",
            run_id="run-denied",
        )
        self.seed_call(
            other_session.id,
            tenant_id,
            tool_call_id="tc-other-session-solve",
            run_id="run-other-session",
        )
        self.seed_call(
            foreign_task_id,
            foreign_tenant,
            tool_call_id="tc-foreign-tenant-solve",
            run_id="run-foreign-tenant",
        )
        unverified_report = self.seed_report(
            task_id, tenant_id, validation_state="unverified"
        )
        pending_review_report = self.seed_report(
            task_id, tenant_id, validation_state="failed"
        )
        foreign_verified_report = self.seed_report(
            foreign_task_id, foreign_tenant, validation_state="verified"
        )
        cross_session_raw = self.seed_raw_record(
            other_session.id, tenant_id, user_id
        )

        bad_refs = [
            "tc-bash-draft",
            "tc-solve-failed",
            "run-failed",
            "tc-solve-pending",
            "run-pending",
            "tc-solve-denied",
            "run-denied",
            "tc-other-session-solve",
            "run-other-session",
            "tc-foreign-tenant-solve",
            "run-foreign-tenant",
            str(unverified_report.id),
            str(pending_review_report.id),
            str(foreign_verified_report.id),
            f"raw:{cross_session_raw.id}",
            str(cross_session_raw.id),
            str(uuid4()),
            "totally-bogus-reference",
        ]
        for ref in bad_refs:
            task = self.create_task(
                client, task_id, "负向数值任务", numerical=True
            )
            response = self.patch_task(client, task_id, task, [ref])
            assert response.status_code == 403, (ref, response.content)
            row = TeamTaskRow.objects.using("session").get(id=task["id"])
            assert row.status == task["status"]
            assert row.version == task["version"]

    def test_non_numerical_patch_record_refs_rules_unchanged(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        client = self.internal(task_id, tenant_id, user_id)
        self.seed_call(
            task_id,
            tenant_id,
            tool_call_id="tc-formal-plain",
            run_id="run-formal-plain",
        )
        verified_report = self.seed_report(
            task_id, tenant_id, validation_state="verified"
        )
        raw_record = self.seed_raw_record(task_id, tenant_id, user_id)

        for ref in (
            "tc-formal-plain",
            "run-formal-plain",
            str(verified_report.id),
        ):
            task = self.create_task(
                client, task_id, "普通任务", numerical=False
            )
            response = self.patch_task(client, task_id, task, [ref])
            assert response.status_code == 403, (ref, response.content)

        raw_ok = self.create_task(client, task_id, "普通raw任务", numerical=False)
        response = self.patch_task(client, task_id, raw_ok, [f"raw:{raw_record.id}"])
        assert response.status_code == 200, response.content

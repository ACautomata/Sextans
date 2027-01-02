from __future__ import annotations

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
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient
from test_collaboration_api import make_task

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestTeamTaskNumericalFlagRemoved:
    def internal(self, task_id, tenant_id, user_id):
        token = jwt.encode(
            {
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "request_id": "team-task-record-refs-test",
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
    def test_create_list_and_patch_reject_numerical_flag(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        client = self.internal(task_id, tenant_id, user_id)
        collection_url = f"/internal/research-tasks/{task_id}/team-tasks"

        rejected = client.post(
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
        assert rejected.status_code == 400, rejected.content

        created = client.post(
            collection_url,
            {
                "title": "求解吸附自由能",
                "detail": "正式数值计算任务",
                "assignee_actor_id": "main",
                "idempotency_key": "plain-create-1",
            },
            format="json",
        )
        assert created.status_code == 202, created.content
        task = created.json()["task"]
        assert "requires_numerical" not in task

        listed = client.get(collection_url)
        assert listed.status_code == 200
        by_id = {item["id"]: item for item in listed.json()["tasks"]}
        assert "requires_numerical" not in by_id[task["id"]]

        patch_with_flag = client.patch(
            f"{collection_url}/{task['id']}",
            {"expected_version": 1, "status": "executing", "requires_numerical": True},
            format="json",
        )
        assert patch_with_flag.status_code == 400

        row = TeamTaskRow.objects.using("session").get(id=task["id"])
        assert row.status == task["status"]
        assert row.version == 1
        column_names = {field.name for field in TeamTaskRow._meta.get_fields()}
        assert "requires_numerical" not in column_names

    def test_openapi_team_task_schema_omits_numerical_flag(self) -> None:
        schema = SchemaGenerator().get_schema(public=True)
        props = schema["components"]["schemas"]["TeamTask"]["properties"]
        assert "requires_numerical" not in props


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
class TestTeamTaskBaselineSchema:
    def test_baseline_has_no_requires_numerical_column(self) -> None:
        db = settings.DATABASES["session"]
        db_dsn = (
            f"host={db['HOST']} port={db['PORT']} user={db['USER']} "
            f"password={db['PASSWORD']} dbname={db['NAME']}"
        )
        with psycopg.connect(db_dsn) as conn:
            column = conn.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'session' AND table_name = 'team_task' "
                "AND column_name = 'requires_numerical'"
            ).fetchone()
            assert column is None
        call_command("makemigrations", "session_db", dry_run=True, check=True, verbosity=0)

    def test_baseline_and_initdb_drop_team_task_runtime_grant(self) -> None:
        baseline = (
            REPO_ROOT / "services/control-plane/adapter/db/session/migrations/0001_initial.py"
        ).read_text()
        assert "GRANT SELECT ON session.team_task" not in baseline
        assert "TEAM_TASK_READ_GRANT_SQL" not in baseline
        sql_text = (
            REPO_ROOT / "deploy/compose/initdb/02-runtime-least-privilege.sql"
        ).read_text()
        compact = " ".join(sql_text.split())
        assert "GRANT SELECT ON session.team_task" not in compact


@pytest.mark.django_db(databases=["default", "session"])
class TestTeamTaskRecordRefs:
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

    def seed_call(self, session_id, tenant_id, *, tool_call_id: str) -> None:
        ToolCallRow.objects.using("session").create(
            session_id=session_id,
            tenant_id=tenant_id,
            tool_call_id=tool_call_id,
            mcp_server="numerics",
            tool_name="solve_model",
            input={"params": {}},
            output={"run_status": "succeeded", "run_id": "run-evidence"},
            status="success",
            review_result="allow",
            created_at=datetime.now(UTC),
        )

    def seed_report(self, session_id, tenant_id) -> ArtifactRow:
        return ArtifactRow.objects.using("session").create(
            session_id=session_id,
            tenant_id=tenant_id,
            artifact_type="experiment_planning_report",
            title="已核验实验规划报告",
            validation_state="verified",
            status="approved",
            created_at=datetime.now(UTC),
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

    def create_task(self, client: APIClient, task_id, title: str) -> dict:
        response = client.post(
            f"/internal/research-tasks/{task_id}/team-tasks",
            {
                "title": title,
                "assignee_actor_id": "main",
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

    def test_composing_task_without_evidence_refs_is_accepted(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        client = self.internal(task_id, tenant_id, user_id)

        no_refs = self.create_task(client, task_id, "无证据完成任务")
        response = self.patch_task(client, task_id, no_refs, [])
        assert response.status_code == 200, response.content
        body = response.json()["task"]
        assert body["status"] == "completed"
        assert body["record_refs"] == []

        raw_record = self.seed_raw_record(task_id, tenant_id, user_id)
        with_raw = self.create_task(client, task_id, "带原始记录完成任务")
        response = self.patch_task(client, task_id, with_raw, [f"raw:{raw_record.id}"])
        assert response.status_code == 200, response.content
        body = response.json()["task"]
        assert body["status"] == "completed"
        assert body["record_refs"] == [f"raw:{raw_record.id}"]

    def test_record_refs_reject_non_raw_and_cross_scope_references(self) -> None:
        task_id, tenant_id, user_id, _ = make_task()
        other_session = self.seed_session(tenant_id, user_id)
        foreign_task_id, foreign_tenant, foreign_user, _ = make_task()
        client = self.internal(task_id, tenant_id, user_id)

        self.seed_call(task_id, tenant_id, tool_call_id="tc-formal-alpha")
        report = self.seed_report(task_id, tenant_id)
        cross_session_raw = self.seed_raw_record(other_session.id, tenant_id, user_id)
        foreign_raw = self.seed_raw_record(foreign_task_id, foreign_tenant, foreign_user)

        bad_refs = [
            "tc-formal-alpha",
            "run-evidence",
            str(report.id),
            f"raw:{cross_session_raw.id}",
            f"raw:{foreign_raw.id}",
            str(cross_session_raw.id),
            str(uuid4()),
            "totally-bogus-reference",
        ]
        for ref in bad_refs:
            task = self.create_task(client, task_id, "负向记录引用任务")
            response = self.patch_task(client, task_id, task, [ref])
            assert response.status_code == 403, (ref, response.content)
            row = TeamTaskRow.objects.using("session").get(id=task["id"])
            assert row.status == task["status"]
            assert row.version == task["version"]

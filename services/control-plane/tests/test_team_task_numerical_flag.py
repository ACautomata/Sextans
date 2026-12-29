from __future__ import annotations

from pathlib import Path

import jwt
import psycopg
import pytest
from adapter.db.session.models import TeamTask as TeamTaskRow
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient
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
                    conn.execute("DROP ROLE IF EXISTS agent_runtime")

    def test_initdb_least_privilege_sql_grants_team_task_select(self) -> None:
        sql_text = (
            REPO_ROOT / "deploy/compose/initdb/02-runtime-least-privilege.sql"
        ).read_text()
        assert "session.team_task" in sql_text
        compact = " ".join(sql_text.split())
        assert "GRANT SELECT ON session.team_task TO agent_runtime" in compact

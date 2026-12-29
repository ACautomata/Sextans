from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import TeamTask as TeamTaskRow
from adapter.db.session.models import ToolCall as ToolCallRow
from asgiref.sync import sync_to_async
from django.conf import settings
from langchain_core.messages import AIMessage
from psycopg import sql
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive.memory import InMemoryArchiveRecorder
from runtime.app.events import NullEventWriter
from runtime.app.execution.stack import ExecutionStack
from runtime.app.llm import ScriptedToolModel
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.review_records import (
    PostgresFormalSolveRecordSource,
    PostgresTeamTaskReviewSource,
)
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import ReviewMode


class SolveRecordSeed:
    def dsn(self, db_name: str | None = None) -> str:
        db = settings.DATABASES["session"]
        name = db_name or db["NAME"]
        return (
            f"host={db['HOST']} port={db['PORT']} user={db['USER']} "
            f"password={db['PASSWORD']} dbname={name}"
        )

    def create_session(self, tenant_id, user_id) -> SessionRow:
        now = datetime.now(UTC)
        return SessionRow.objects.using("session").create(
            id=uuid4(),
            tenant_id=tenant_id,
            user_id=user_id,
            kind="research_task",
            status="active",
            title="数值门禁测试会话",
            created_at=now,
            updated_at=now,
        )

    def add_tool_call(
        self,
        session: SessionRow,
        *,
        tool_call_id: str,
        tool_name: str = "solve_model",
        mcp_server: str = "numerics",
        status: str = "success",
        review_result: str | None = "allow",
        input_data: dict | None = None,
        output: dict | None = None,
    ) -> None:
        ToolCallRow.objects.using("session").create(
            session_id=session.id,
            tenant_id=session.tenant_id,
            tool_call_id=tool_call_id,
            mcp_server=mcp_server,
            tool_name=tool_name,
            input=input_data if input_data is not None else {},
            output=output,
            status=status,
            review_result=review_result,
            created_at=datetime.now(UTC),
        )

    def add_task(
        self,
        session: SessionRow,
        *,
        requires_numerical: bool,
        record_refs: list[str],
    ) -> TeamTaskRow:
        now = datetime.now(UTC)
        return TeamTaskRow.objects.using("session").create(
            tenant_id=session.tenant_id,
            user_id=session.user_id,
            research_task_id=session.id,
            title="任务",
            assignee_actor_id="main",
            creator_actor_id="main",
            status="executing",
            requires_numerical=requires_numerical,
            record_refs=record_refs,
            idempotency_key=uuid4().hex,
            created_at=now,
            updated_at=now,
        )

    def add_artifact(
        self,
        session: SessionRow,
        *,
        artifact_type: str,
        validation_state: str,
    ) -> ArtifactRow:
        now = datetime.now(UTC)
        return ArtifactRow.objects.using("session").create(
            session_id=session.id,
            tenant_id=session.tenant_id,
            artifact_type=artifact_type,
            title="产物",
            validation_state=validation_state,
            status="pending_review",
            created_at=now,
        )

    def populate_solve(self, tenant_a, tenant_b, user_id) -> str:
        s1 = self.create_session(tenant_a, user_id)
        s2 = self.create_session(tenant_a, user_id)
        s3 = self.create_session(tenant_b, user_id)
        self.add_tool_call(
            s1,
            tool_call_id="tc-ok-1",
            input_data={"params": {"a": 2.0}},
            output={"run_status": "succeeded", "run_id": "run-ok-1", "params": {"a": 9.0}},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-ok-2",
            review_result="escalate",
            input_data={},
            output={"run_status": "succeeded", "run_id": "run-ok-2", "params": {"b": 3.0}},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-bash",
            tool_name="Bash",
            mcp_server="sandbox-bash",
            input_data={},
            output={"run_status": "succeeded", "run_id": "run-bash"},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-wrong-server",
            mcp_server="other-server",
            output={"run_status": "succeeded", "run_id": "run-other"},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-deny",
            review_result="deny",
            status="error",
            output={"run_status": "succeeded", "run_id": "run-deny"},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-null-review",
            review_result=None,
            output={"run_status": "succeeded", "run_id": "run-nr"},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-failed-run",
            output={"run_status": "failed", "run_id": "run-f"},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-timeout-run",
            output={"run_status": "timeout", "run_id": "run-t"},
        )
        self.add_tool_call(
            s1,
            tool_call_id="tc-pending-output",
            output={"pending": True, "run_status": "running", "run_id": "run-p"},
        )
        self.add_tool_call(s1, tool_call_id="tc-running", status="pending", output=None)
        self.add_tool_call(
            s2,
            tool_call_id="tc-other-session",
            output={"run_status": "succeeded", "run_id": "run-s2"},
        )
        self.add_tool_call(
            s3,
            tool_call_id="tc-other-tenant",
            output={"run_status": "succeeded", "run_id": "run-s3"},
        )
        return str(s1.id)

    def populate_tasks(self, tenant_a, tenant_b, user_id) -> tuple[str, str, str]:
        s1 = self.create_session(tenant_a, user_id)
        s2 = self.create_session(tenant_a, user_id)
        s3 = self.create_session(tenant_b, user_id)
        t1 = self.add_task(s1, requires_numerical=True, record_refs=["run-1"])
        self.add_task(s1, requires_numerical=False, record_refs=[])
        self.add_task(s2, requires_numerical=True, record_refs=[])
        self.add_task(s3, requires_numerical=True, record_refs=[])
        verified = self.add_artifact(
            s2, artifact_type="experiment_planning_report", validation_state="verified"
        )
        self.add_artifact(
            s1, artifact_type="experiment_planning_report", validation_state="unverified"
        )
        self.add_artifact(s1, artifact_type="experiment_plan", validation_state="verified")
        self.add_artifact(
            s3, artifact_type="experiment_planning_report", validation_state="verified"
        )
        return str(s1.id), str(t1.id), str(verified.id)


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
class TestPostgresReviewRecordSources:
    async def test_solve_record_source_whitelist_and_scope(self) -> None:
        tenant_a, tenant_b, user_id = uuid4(), uuid4(), uuid4()
        session_id = await sync_to_async(SolveRecordSeed().populate_solve)(
            tenant_a, tenant_b, user_id
        )
        pool = AsyncConnectionPool(
            conninfo=SolveRecordSeed().dsn(), open=False, kwargs={"autocommit": True}
        )
        await pool.open()
        try:
            source = PostgresFormalSolveRecordSource(pool)
            evidence = await source.fetch_solve_records(str(tenant_a), session_id)
        finally:
            await pool.close()

        confirmed = {row["tool_call_id"]: row for row in evidence.confirmed_runs}
        assert set(confirmed) == {"tc-ok-1", "tc-ok-2"}
        assert confirmed["tc-ok-1"]["run_id"] == "run-ok-1"
        assert confirmed["tc-ok-1"]["params"] == {"a": 2.0}
        assert confirmed["tc-ok-2"]["run_id"] == "run-ok-2"
        assert confirmed["tc-ok-2"]["params"] == {"b": 3.0}
        assert evidence.in_flight_tool_call_ids == frozenset({"tc-running"})

    async def test_team_task_source_and_verified_reports_scope(self) -> None:
        tenant_a, tenant_b, user_id = uuid4(), uuid4(), uuid4()
        session_id, task_id, report_id = await sync_to_async(SolveRecordSeed().populate_tasks)(
            tenant_a, tenant_b, user_id
        )
        pool = AsyncConnectionPool(
            conninfo=SolveRecordSeed().dsn(), open=False, kwargs={"autocommit": True}
        )
        await pool.open()
        try:
            source = PostgresTeamTaskReviewSource(pool)
            evidence = await source.fetch_team_task_evidence(str(tenant_a), session_id)
        finally:
            await pool.close()

        assert len(evidence.team_tasks) == 2
        by_id = {item["id"]: item for item in evidence.team_tasks}
        assert by_id[task_id]["requires_numerical"] is True
        assert by_id[task_id]["record_refs"] == ["run-1"]
        assert evidence.verified_report_ids == frozenset({report_id})

    def test_agent_runtime_role_can_select_granted_tables_only(self) -> None:
        role_name = f"test_agent_rt_{uuid4().hex[:10]}"
        admin_dsn = SolveRecordSeed().dsn("postgres")
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role_name)))
        try:
            with psycopg.connect(SolveRecordSeed().dsn()) as conn:
                with conn.transaction():
                    conn.execute(
                        sql.SQL("GRANT USAGE ON SCHEMA session TO {}").format(
                            sql.Identifier(role_name)
                        )
                    )
                    conn.execute(
                        sql.SQL(
                            "GRANT SELECT ON session.tool_call, session.artifact, "
                            "session.team_task TO {}"
                        ).format(sql.Identifier(role_name))
                    )
                    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role_name)))
                    conn.execute("SELECT tool_call_id FROM session.tool_call LIMIT 1").fetchall()
                    conn.execute("SELECT id FROM session.team_task LIMIT 1").fetchall()
                    conn.execute("SELECT id FROM session.artifact LIMIT 1").fetchall()
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        conn.execute("SELECT id FROM session.session LIMIT 1").fetchall()
                conn.rollback()
            with psycopg.connect(SolveRecordSeed().dsn()) as conn2:
                with conn2.transaction():
                    conn2.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role_name)))
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        conn2.execute("UPDATE session.team_task SET title = 'x' WHERE false")
                conn2.rollback()
        finally:
            with psycopg.connect(admin_dsn, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role_name)))
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name)))


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
class TestRealAdaptersInExecutionStack:
    def populate(self, tenant_id, user_id) -> tuple[str, str]:
        seed = SolveRecordSeed()
        session = seed.create_session(tenant_id, user_id)
        seed.add_tool_call(
            session,
            tool_call_id="tc-stack-solve",
            input_data={"params": {"t": 300}},
            output={"run_status": "succeeded", "run_id": "run-stack-1", "params": {"t": 300}},
        )
        seed.add_tool_call(
            session,
            tool_call_id="tc-stack-bash",
            tool_name="Bash",
            mcp_server="sandbox-bash",
            output={"exit_code": 0, "run_id": "draft-run"},
        )
        task = seed.add_task(
            session, requires_numerical=True, record_refs=[]
        )
        return str(session.id), str(task.id)

    def report_args(self, tool_call_id: str, run_id: str) -> dict:
        return {
            "report": {
                "goal": "验证催化温度对收率的影响",
                "model_rationale": "基于本会话正式数值求解结果",
                "quoted_metrics": [
                    {
                        "name": "收率",
                        "metric_key": "yield_rate",
                        "value": 1.2,
                        "unit": "1",
                        "run_id": run_id,
                        "tool_call_id": tool_call_id,
                    }
                ],
                "run_refs": [
                    {
                        "tool_call_id": tool_call_id,
                        "run_id": run_id,
                        "purpose": "正式收率依据",
                    }
                ],
            }
        }

    def stack(self, pool: AsyncConnectionPool) -> ExecutionStack:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        return ExecutionStack(
            llm=ScriptedToolModel(turns=[AIMessage(content="好的")]),
            tools={},
            skills=skills,
            catalog=catalog,
            policy=ReviewPolicy(DeterministicReviewRules.default(skills, catalog)),
            events=NullEventWriter(),
            operations=None,
            archive=InMemoryArchiveRecorder(),
            declarations=None,
            formal_solve_source=PostgresFormalSolveRecordSource(pool),
            team_task_source=PostgresTeamTaskReviewSource(pool),
        )

    def review_state(
        self, tenant_id: str, session_id: str, calls: list[dict]
    ) -> dict:
        return {
            "tenant_id": tenant_id,
            "user_id": str(uuid4()),
            "session_id": session_id,
            "request_id": "req-stack-pg",
            "run_id": "run-stack-pg",
            "active_skills": ["numerical_modeling"],
            "review_mode": ReviewMode.AUTO.value,
            "messages": [AIMessage(content="", tool_calls=calls)],
        }

    async def test_real_postgres_sources_drive_review_policy_outcomes(self) -> None:
        tenant_id = uuid4()
        session_id, task_id = await sync_to_async(self.populate)(tenant_id, uuid4())
        pool = AsyncConnectionPool(
            conninfo=SolveRecordSeed().dsn(), open=False, kwargs={"autocommit": True}
        )
        await pool.open()
        try:
            stack = self.stack(pool)
            valid_submit = await stack.review.auto_review(
                self.review_state(
                    str(tenant_id),
                    session_id,
                    [
                        {
                            "name": "submit_experiment_planning_report",
                            "args": self.report_args("tc-stack-solve", "run-stack-1"),
                            "id": "tc-sub-ok",
                        }
                    ],
                )
            )
            decision = valid_submit["pending_review"]["decisions"][0]
            assert decision["decision"] == "escalate"
            assert decision["rule"] == "consequential_publication"
            assert valid_submit["pending_gate"] is not None

            bash_ref = await stack.review.auto_review(
                self.review_state(
                    str(tenant_id),
                    session_id,
                    [
                        {
                            "name": "submit_experiment_planning_report",
                            "args": self.report_args("tc-stack-bash", "draft-run"),
                            "id": "tc-sub-bash",
                        }
                    ],
                )
            )
            denied = bash_ref["pending_review"]["decisions"][0]
            assert denied["decision"] == "deny"
            assert denied["rule"] == "numerical_plan_reference"
            assert denied["code"] == "CITED_RUN_NOT_SUCCEEDED"
            assert bash_ref["pending_gate"] is None

            task_ok = await stack.review.auto_review(
                self.review_state(
                    str(tenant_id),
                    session_id,
                    [
                        {
                            "name": "update_team_task",
                            "args": {
                                "task_id": task_id,
                                "expected_version": 1,
                                "status": "completed",
                                "record_refs": ["tc-stack-solve"],
                            },
                            "id": "tc-task-ok",
                        }
                    ],
                )
            )
            assert task_ok["pending_review"]["decisions"][0]["decision"] != "deny"

            task_bad = await stack.review.auto_review(
                self.review_state(
                    str(tenant_id),
                    session_id,
                    [
                        {
                            "name": "update_team_task",
                            "args": {
                                "task_id": task_id,
                                "expected_version": 1,
                                "status": "completed",
                                "record_refs": ["tc-stack-bash"],
                            },
                            "id": "tc-task-bad",
                        }
                    ],
                )
            )
            task_decision = task_bad["pending_review"]["decisions"][0]
            assert task_decision["decision"] == "deny"
            assert task_decision["rule"] == "numerical_team_task_completion"
        finally:
            await pool.close()

    async def test_agent_runtime_role_executes_both_postgres_adapters(self) -> None:
        tenant_id, user_id = uuid4(), uuid4()
        session_id, _task_id = await sync_to_async(self.populate)(tenant_id, user_id)
        has_role = await sync_to_async(self.role_exists)("agent_runtime")
        if not has_role:
            pytest.skip("agent_runtime role not provisioned in test cluster")
        pool = AsyncConnectionPool(
            conninfo=SolveRecordSeed().dsn() + " options='-c role=agent_runtime'",
            open=False,
            kwargs={"autocommit": True},
        )
        await pool.open()
        try:
            solve = await PostgresFormalSolveRecordSource(pool).fetch_solve_records(
                str(tenant_id), session_id
            )
            team = await PostgresTeamTaskReviewSource(pool).fetch_team_task_evidence(
                str(tenant_id), session_id
            )
            assert [r["tool_call_id"] for r in solve.confirmed_runs] == ["tc-stack-solve"]
            assert len(team.team_tasks) == 1
            assert all(r["task_id"] for r in team.team_tasks)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                async with pool.connection() as conn:
                    await conn.execute(
                        "UPDATE session.team_task SET title = title WHERE false"
                    )
        finally:
            await pool.close()

    @staticmethod
    def role_exists(name: str) -> bool:
        with psycopg.connect(SolveRecordSeed().dsn("postgres")) as conn:
            return conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)
            ).fetchone() is not None

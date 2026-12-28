from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from application.artifact.model import InvalidArtifactInput
from application.artifact.validation import AuthoritativeArtifactValidation
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from planning.config import Settings
from planning.main import PlanningApplication
from postgres_harness import DbHandle, LiveAppServer, PlanningPostgresCluster, ToolCallSeeder
from runtime.app.skills.catalog import ToolCatalog
from sextans.common import InternalToken
from sextans.contracts import (
    ArtifactCard,
    MCPErrorEnvelope,
    SubmitExperimentPlanningReportOutput,
    ToolResultEnvelope,
    ValidateExperimentPlanningReportOutput,
    ValidationReport,
)

SECRET = "planning-tools-itest-secret-0123456789abcdef"
SERVICE_ROOT = Path(__file__).resolve().parents[1]

_SUBMIT = "submit_experiment_planning_report"
_VALIDATE = "validate_experiment_planning_report"
_SEARCH = "search_experiment_planning_reports"
_GET_REPORT = "get_validation_report"

_seeder = ToolCallSeeder()


class PlanningToolHarness:
    def __init__(self, db: DbHandle, server: LiveAppServer) -> None:
        self.db = db
        self.server = server
        self.tenant_id = str(uuid4())
        self.session_id = str(uuid4())
        self.user_id = str(uuid4())
        _seeder.seed_session(self.db, self.tenant_id, self.session_id, self.user_id)

    def token(
        self,
        *,
        scope: str = "mcp:planning",
        role: str = "researcher",
        session_id: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        include_session: bool = True,
    ) -> str:
        sid = session_id if session_id is not None else self.session_id
        if not include_session:
            sid = None
        return InternalToken.issue(
            secret=SECRET,
            tenant_id=tenant_id or self.tenant_id,
            user_id=user_id or self.user_id,
            request_id=uuid4().hex,
            scope=scope,
            role=role,
            session_id=sid,
        )

    @asynccontextmanager
    async def client(self, token: str | None = None) -> AsyncIterator[Client]:
        transport = StreamableHttpTransport(
            f"{self.server.base_url}/mcp",
            headers={"Authorization": f"Bearer {token or self.token()}"},
        )
        async with Client(transport) as client:
            yield client

    def report(self, **overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "goal": "优化催化反应温度并提高目标产物收率",
            "model_rationale": "基于当前会话正式求解结果选择热力学稳定区间。",
            "parameters": {"temp_k": 300.5},
            "quoted_metrics": [
                {
                    "name": "目标产物收率",
                    "metric_key": "yield_rate",
                    "value": 1.25,
                    "unit": "1",
                    "run_id": "run-1",
                    "tool_call_id": "tc-solve-1",
                }
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-solve-1",
                    "run_id": "run-1",
                    "purpose": "提供目标产物收率实测值",
                }
            ],
            "objective_constraints": [
                {
                    "name": "收率下限",
                    "metric_key": "yield_rate",
                    "target": 1.2,
                    "tolerance": 0.1,
                }
            ],
        }
        base.update(overrides)
        return base

    def cite(self, tool_call_id: str, run_id: str = "run-1") -> dict[str, Any]:
        return {"tool_call_id": tool_call_id, "run_id": run_id, "purpose": "核对目标产物收率"}

    def metric(self, tool_call_id: str, run_id: str = "run-1") -> dict[str, Any]:
        return {
            "name": "目标产物收率",
            "metric_key": "yield_rate",
            "value": 1.25,
            "unit": "1",
            "run_id": run_id,
            "tool_call_id": tool_call_id,
        }

    def seed_solve(
        self,
        tool_call_id: str = "tc-solve-1",
        run_id: str = "run-1",
        metric_value: float = 1.25,
        **kwargs: Any,
    ) -> None:
        output = kwargs.pop(
            "output_json",
            json.dumps(
                {
                    "run_id": run_id,
                    "run_status": "succeeded",
                    "params": {"temp_k": 300.5},
                    "metrics": {"yield_rate": metric_value},
                }
            ),
        )
        input_json = kwargs.pop("input_json", json.dumps({"params": {"temp_k": 300.5}}))
        _seeder.seed_tool_call(
            self.db,
            kwargs.pop("tenant_id", self.tenant_id),
            kwargs.pop("session_id", self.session_id),
            tool_call_id,
            input_json=input_json,
            output_json=output,
            **kwargs,
        )

    def counts(self) -> tuple[int, int]:
        with psycopg.connect(self.db.admin_dsn()) as conn:
            row = conn.execute(
                "SELECT "
                "(SELECT count(*) FROM mcp_planning.report_submission), "
                "(SELECT count(*) FROM mcp_planning.report_publication)"
            ).fetchone()
        assert row is not None
        return int(row[0]), int(row[1])


class McpToolFixtures:
    @pytest.fixture
    async def harness(
        self, planning_cluster: PlanningPostgresCluster
    ) -> AsyncIterator[PlanningToolHarness]:
        name = planning_cluster.create_database()
        db = DbHandle(cluster=planning_cluster, name=name)
        settings = Settings(
            database_url=db.owner_url(),
            internal_jwt_secret=SECRET,
            required_scope="mcp:planning",
        )
        live = LiveAppServer(PlanningApplication(settings).app)
        try:
            await live.start()
            yield PlanningToolHarness(db, live)
        finally:
            await live.stop()
            planning_cluster.drop_database(name)


_harness_fixtures = McpToolFixtures()
harness = _harness_fixtures.harness


class TestSubmitAndReportReadback:
    async def test_submit_pass_binds_card_and_get_validation_report_returns_bare_card(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve()
        async with h.client() as client:
            tools = {t.name: t for t in await client.list_tools()}
            assert {_SUBMIT, _VALIDATE, _SEARCH, _GET_REPORT} <= set(tools)

            result = await client.call_tool(
                _SUBMIT, {"report": h.report(), "operation_id": "op-pass-1"}
            )
            assert result.is_error is False
            out = SubmitExperimentPlanningReportOutput.model_validate(result.structured_content)
            assert out.ok is True and out.published is True
            assert out.report_id is not None
            card_model = out.artifact_card
            assert card_model is not None
            assert str(card_model.artifact_id) == out.report_id
            card = result.structured_content["artifact_card"]
            assert card["validation"]["artifact_id"] == out.report_id
            assert card["validation"]["artifact_payload_hash"] == card["validation"]["input_hash"]
            ValidationReport.model_validate(card["validation"])

            meta_envelope = ToolResultEnvelope.model_validate(result.meta["sextans"])
            assert meta_envelope.data == result.structured_content
            assert len(meta_envelope.declarations) == 1
            declaration = meta_envelope.declarations[0]
            assert declaration.type == "domain.validation.completed"
            assert declaration.validation_id == out.validation.validation_id
            assert declaration.status.value == "passed"

            validation_id = out.validation.validation_id
            service_token = h.token(
                user_id="control-plane-validation", role="", include_session=False
            )
            async with h.client(service_token) as service_client:
                read = await service_client.call_tool(_GET_REPORT, {"validation_id": validation_id})
            assert read.is_error is False
            bare = read.structured_content
            assert bare == {"ok": True, "artifact_card": card}
            assert "data" not in bare and "schema_version" not in bare
            rehydrated = ArtifactCard.model_validate(bare["artifact_card"])
            assert rehydrated == card_model
            assert rehydrated.validation is not None
            assert rehydrated.validation.binds_payload(rehydrated.payload)

            cross = await client.call_tool(_GET_REPORT, {"validation_id": validation_id})
            assert cross.is_error is False
            # Own tenant still works; cross tenant must be NOT_FOUND.
            assert cross.structured_content["ok"] is True

            other_token = h.token(tenant_id=str(uuid4()), include_session=False)
            async with h.client(other_token) as other_client:
                denied = await other_client.call_tool(_GET_REPORT, {"validation_id": validation_id})
            assert denied.is_error is False
            assert denied.structured_content["ok"] is False
            MCPErrorEnvelope.model_validate(denied.structured_content)
            assert denied.structured_content["error"]["code"] == "NOT_FOUND"
            assert "data" not in denied.structured_content
            assert "schema_version" not in denied.structured_content

        assert h.counts() == (1, 1)

    async def test_submit_bash_fails_and_missing_run_is_indeterminate_without_publication(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve(tool_name="Bash", mcp_server="sandbox-bash")
        async with h.client() as client:
            failed = await client.call_tool(_SUBMIT, {"report": h.report()})
            assert failed.is_error is False
            f_out = SubmitExperimentPlanningReportOutput.model_validate(failed.structured_content)
            assert f_out.ok is True and f_out.published is False
            assert f_out.report_id is None and f_out.artifact_card is None
            assert f_out.validation.status.value == "failed"
            messages = " ".join(v.message for v in f_out.validation.violations)
            assert "非正式求解记录" in messages
            assert "Bash" not in messages
            f_env = ToolResultEnvelope.model_validate(failed.meta["sextans"])
            assert f_env.declarations[0].status.value == "failed"

            missing_report = h.report(
                run_refs=[
                    {
                        "tool_call_id": "tc-does-not-exist",
                        "run_id": "run-x",
                        "purpose": "测试不存在的记录",
                    }
                ],
                quoted_metrics=[
                    {
                        "name": "指标",
                        "metric_key": "yield_rate",
                        "value": 1.25,
                        "unit": "1",
                        "run_id": "run-x",
                        "tool_call_id": "tc-does-not-exist",
                    }
                ],
            )
            ind = await client.call_tool(_SUBMIT, {"report": missing_report})
            i_out = SubmitExperimentPlanningReportOutput.model_validate(ind.structured_content)
            assert i_out.published is False and i_out.artifact_card is None
            assert i_out.validation.status.value == "indeterminate"
            assert "稍后重试" in " ".join(i.message for i in i_out.validation.indeterminate)

        assert h.counts() == (2, 0)


class TestPlanningSchemasAndPrecheck:
    async def test_tool_schemas_match_spec_signatures(self, harness: PlanningToolHarness) -> None:
        async with harness.client() as client:
            tools = {t.name: t for t in await client.list_tools()}
        for name in (_SUBMIT, _VALIDATE):
            schema = tools[name].input_schema
            assert schema["additionalProperties"] is False
            assert schema["required"] == ["report"]
            report_schema = schema["properties"]["report"]
            assert report_schema["additionalProperties"] is False
            assert set(report_schema["required"]) == {
                "goal",
                "model_rationale",
                "quoted_metrics",
                "run_refs",
            }
            assert "template_id" not in report_schema.get("properties", {})
            assert "bill_of_materials" not in report_schema.get("properties", {})
        assert set(tools[_SEARCH].input_schema["properties"]) == {
            "query",
            "limit",
            "offset",
            "artifact_id",
        }
        assert set(tools[_GET_REPORT].input_schema["properties"]) == {"validation_id"}

    async def test_invalid_report_returns_invalid_input_without_persisting(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve()
        bad_reports = [
            h.report(template_id="wet-lab-template"),
            h.report(bill_of_materials={"管": 1}),
            h.report(goal=""),
            h.report(parameters={"temp_k": True}),
            h.report(quoted_metrics=[]),
            h.report(
                run_refs=[
                    {
                        "tool_call_id": "tc-solve-1",
                        "run_id": "run-1",
                        "purpose": "第一条",
                    },
                    {
                        "tool_call_id": "tc-solve-1",
                        "run_id": "run-1",
                        "purpose": "重复引用同一运行",
                    },
                ]
            ),
            h.report(
                quoted_metrics=[
                    {
                        "name": "未声明引用的指标",
                        "metric_key": "yield_rate",
                        "value": 1.25,
                        "unit": "1",
                        "run_id": "run-other",
                        "tool_call_id": "tc-other",
                    }
                ]
            ),
        ]
        async with h.client() as client:
            for bad in bad_reports:
                for tool_name in (_SUBMIT, _VALIDATE):
                    res = await client.call_tool(tool_name, {"report": bad})
                    assert res.is_error is False
                    err = MCPErrorEnvelope.model_validate(res.structured_content)
                    assert err.error.code.value == "INVALID_INPUT"
                    assert err.error.message.strip()
                    assert "data" not in res.structured_content
        assert h.counts() == (0, 0)

    async def test_validate_only_audit_and_viewer_allowed_and_no_idempotency(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve()
        viewer_token = h.token(role="viewer")
        submission_ids: set[str] = set()
        async with h.client(viewer_token) as client:
            for _ in range(2):
                res = await client.call_tool(
                    _VALIDATE, {"report": h.report(), "operation_id": "op-shared"}
                )
                assert res.is_error is False
                out = ValidateExperimentPlanningReportOutput.model_validate(res.structured_content)
                assert out.ok is True and out.validation.status.value == "passed"
                assert "artifact_card" not in res.structured_content
                assert "report_id" not in res.structured_content
                submission_ids.add(out.submission_id)
                env = ToolResultEnvelope.model_validate(res.meta["sextans"])
                assert env.declarations[0].type == "domain.validation.completed"

            forbidden = await client.call_tool(
                _SUBMIT, {"report": h.report(), "operation_id": "op-viewer-forbidden"}
            )
            assert forbidden.is_error is False
            ferr = MCPErrorEnvelope.model_validate(forbidden.structured_content)
            assert ferr.error.code.value == "FORBIDDEN"
            assert "data" not in forbidden.structured_content
            assert h.counts() == (2, 0)

        assert len(submission_ids) == 2
        with psycopg.connect(h.db.admin_dsn()) as conn:
            kinds = conn.execute(
                "SELECT submission_kind, operation_id, report_id "
                "FROM mcp_planning.report_submission ORDER BY created_at"
            ).fetchall()
        assert kinds == [("validate_only", None, None), ("validate_only", None, None)]

        async with h.client() as researcher:
            submitted = await researcher.call_tool(
                _SUBMIT, {"report": h.report(), "operation_id": "op-shared"}
            )
            out = SubmitExperimentPlanningReportOutput.model_validate(submitted.structured_content)
            assert out.published is True
            assert out.report_id is not None
        with psycopg.connect(h.db.admin_dsn()) as conn:
            ops = conn.execute(
                "SELECT submission_kind, operation_id FROM mcp_planning.report_submission "
                "WHERE submission_kind = 'submit'"
            ).fetchall()
        assert ops == [("submit", "op-shared")]
        assert h.counts() == (3, 1)


class TestPlanningIdentityAndEvidenceStates:
    async def test_missing_session_claim_rejected_for_submit_and_validate(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve()
        token = h.token(include_session=False)
        async with h.client(token) as client:
            for name in (_SUBMIT, _VALIDATE):
                res = await client.call_tool(name, {"report": h.report()})
                assert res.is_error is False
                err = MCPErrorEnvelope.model_validate(res.structured_content)
                assert err.error.code.value == "INVALID_INPUT"
        assert h.counts() == (0, 0)

    async def test_cross_tenant_not_leaked_pending_convergence_fallback_and_priority(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        other_session = str(uuid4())
        other_tenant = str(uuid4())
        _seeder.seed_session(h.db, other_tenant, other_session, h.user_id)
        _seeder.seed_tool_call(h.db, other_tenant, other_session, "tc-cross-tenant")

        other_session_same_tenant = str(uuid4())
        _seeder.seed_session(h.db, h.tenant_id, other_session_same_tenant, h.user_id)
        _seeder.seed_tool_call(h.db, h.tenant_id, other_session_same_tenant, "tc-cross-session")

        _seeder.seed_tool_call(
            h.db,
            h.tenant_id,
            h.session_id,
            "tc-pending",
            status="pending",
            output_json=None,
            input_json=json.dumps({"params": {"temp_k": 300.5}}),
        )
        _seeder.seed_tool_call(
            h.db,
            h.tenant_id,
            h.session_id,
            "tc-bash",
            tool_name="Bash",
            mcp_server="sandbox-bash",
        )
        h.seed_solve(tool_call_id="tc-fallback", input_json="{}")

        def report_for(ids: list[str]) -> dict[str, Any]:
            return h.report(
                run_refs=[h.cite(tid) for tid in ids],
                quoted_metrics=[h.metric(tid) for tid in ids],
            )

        async with h.client() as client:
            cross_t = await client.call_tool(_VALIDATE, {"report": report_for(["tc-cross-tenant"])})
            t_out = ValidateExperimentPlanningReportOutput.model_validate(
                cross_t.structured_content
            )
            assert t_out.validation.status.value == "indeterminate"
            serialized = json.dumps(t_out.validation.model_dump(mode="json"), ensure_ascii=False)
            assert other_tenant not in serialized
            assert "其他租户" not in serialized

            prio = await client.call_tool(
                _VALIDATE,
                {"report": report_for(["tc-pending", "tc-bash"])},
            )
            p_out = ValidateExperimentPlanningReportOutput.model_validate(prio.structured_content)
            assert p_out.validation.status.value == "failed"
            assert p_out.validation.violations and p_out.validation.indeterminate

            # First submit for op-async is indeterminate; async projection converges the row.
            first_async = await client.call_tool(
                _SUBMIT, {"report": report_for(["tc-pending"]), "operation_id": "op-async"}
            )
            f_out = SubmitExperimentPlanningReportOutput.model_validate(
                first_async.structured_content
            )
            assert f_out.published is False
            assert f_out.validation.status.value == "indeterminate"

            converged_output = json.dumps(
                {
                    "run_id": "run-1",
                    "run_status": "succeeded",
                    "params": {"temp_k": 300.5},
                    "metrics": {"yield_rate": 1.25},
                }
            )
            with psycopg.connect(h.db.admin_dsn()) as conn:
                conn.execute(
                    "UPDATE session.tool_call SET status = 'success', output = %s::jsonb "
                    "WHERE tool_call_id = 'tc-pending'",
                    (converged_output,),
                )

            # Same operation_id replays first indeterminate result, never re-inserts.
            replay_async = await client.call_tool(
                _SUBMIT, {"report": report_for(["tc-pending"]), "operation_id": "op-async"}
            )
            r_out = SubmitExperimentPlanningReportOutput.model_validate(
                replay_async.structured_content
            )
            assert r_out == f_out
            assert r_out.submission_id == f_out.submission_id

            # Fresh validate reflects converged evidence and passes.
            after = await client.call_tool(_VALIDATE, {"report": report_for(["tc-pending"])})
            a_out = ValidateExperimentPlanningReportOutput.model_validate(after.structured_content)
            assert a_out.validation.status.value == "passed"

            # input={} fallback to output.params yields warning and passes_with_warnings.
            fb = await client.call_tool(_VALIDATE, {"report": report_for(["tc-fallback"])})
            fb_out = ValidateExperimentPlanningReportOutput.model_validate(fb.structured_content)
            assert fb_out.validation.status.value == "passed_with_warnings"
            assert any(
                w.code == "run_input_projection_incomplete" for w in fb_out.validation.warnings
            )

            # run_id mismatch fails.
            bad_ref = h.report(
                run_refs=[h.cite("tc-fallback", run_id="run-wrong")],
                quoted_metrics=[h.metric("tc-fallback", run_id="run-wrong")],
            )
            mm2 = await client.call_tool(_VALIDATE, {"report": bad_ref})
            mm_out = ValidateExperimentPlanningReportOutput.model_validate(mm2.structured_content)
            assert mm_out.validation.status.value == "failed"
            assert any(v.code == "run_id_mismatch" for v in mm_out.validation.violations)

        assert h.counts()[1] == 0  # only submissions, nothing published yet


class TestPlanningIdempotencyAndConcurrency:
    async def test_sequential_replay_and_conflict_and_concurrent_lock(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve()

        async with h.client() as client:
            r1 = await client.call_tool(_SUBMIT, {"report": h.report(), "operation_id": "op-seq"})
            r2 = await client.call_tool(_SUBMIT, {"report": h.report(), "operation_id": "op-seq"})
            assert r1.structured_content == r2.structured_content
            assert r1.structured_content["published"] is True
            assert h.counts() == (1, 1)

            conflict = await client.call_tool(
                _SUBMIT,
                {"report": h.report(goal="另一个完全不同的实验规划目标"), "operation_id": "op-seq"},
            )
            assert conflict.is_error is False
            cerr = MCPErrorEnvelope.model_validate(conflict.structured_content)
            assert cerr.error.code.value == "INVALID_INPUT"
            assert cerr.error.details.get("category") == "idempotency_conflict"
            assert h.counts() == (1, 1)

        # Concurrent submissions with the same operation_id share pg_advisory_xact_lock.
        concurrent_body = h.report(goal="并发幂等验证：优化催化反应温度并提高目标产物收率")

        async def one_submit() -> dict[str, Any]:
            async with h.client() as c:
                res = await c.call_tool(
                    _SUBMIT, {"report": concurrent_body, "operation_id": "op-concurrent"}
                )
                assert res.is_error is False
                return res.structured_content

        results = await asyncio.gather(*(one_submit() for _ in range(24)))
        ids = {(r["submission_id"], r["report_id"]) for r in results}
        assert len(ids) == 1
        assert all(r["published"] is True for r in results)
        assert h.counts() == (2, 2)

        # Distinct tenants using the same operation_id do not collide on advisory lock.
        async def tenant_submit() -> dict[str, Any]:
            t_id = str(uuid4())
            s_id = str(uuid4())
            _seeder.seed_session(h.db, t_id, s_id, h.user_id)
            _seeder.seed_tool_call(
                h.db,
                t_id,
                s_id,
                "tc-concurrent-tenant",
                output_json=json.dumps(
                    {
                        "run_id": "run-1",
                        "run_status": "succeeded",
                        "params": {"temp_k": 300.5},
                        "metrics": {"yield_rate": 1.25},
                    }
                ),
            )
            report = h.report(
                run_refs=[h.cite("tc-concurrent-tenant")],
                quoted_metrics=[h.metric("tc-concurrent-tenant")],
            )
            token = h.token(tenant_id=t_id, session_id=s_id)
            async with h.client(token) as c:
                res = await c.call_tool(
                    _SUBMIT, {"report": report, "operation_id": "op-concurrent"}
                )
                return res.structured_content

        other_results = await asyncio.gather(*(tenant_submit() for _ in range(4)))
        assert all(r["published"] is True for r in other_results)
        assert len({r["report_id"] for r in other_results}) == 4
        assert h.counts() == (6, 6)


class PlanningHttpValidationAuthorizer:
    """Mirrors control-plane McpValidationAuthorizer.fetch over real HTTP."""

    def __init__(self, base_url: str, secret: str) -> None:
        self._base_url = base_url
        self._secret = secret

    async def read_report(self, tenant_id: UUID, validation_id: UUID) -> Any:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(tenant_id),
            user_id="control-plane-validation",
            request_id=uuid4().hex,
            scope="mcp:planning",
        )
        transport = StreamableHttpTransport(
            f"{self._base_url}/mcp", headers={"Authorization": f"Bearer {token}"}
        )
        async with Client(transport) as client:
            return await client.call_tool_mcp(_GET_REPORT, {"validation_id": str(validation_id)})

    def fetch(self, tenant_id: UUID, validation_id: UUID, domain: str) -> ArtifactCard | None:
        result = asyncio.run(self.read_report(tenant_id, validation_id))
        payload = result.structured_content or {}
        if payload.get("ok") is False:
            if payload.get("error", {}).get("code") == "NOT_FOUND":
                return None
            raise RuntimeError("权威核验服务拒绝回查")
        card = ArtifactCard.model_validate(payload["artifact_card"])
        if card.validation is None or card.validation.domain != domain:
            raise RuntimeError("领域或核验报告不匹配")
        return card


class TestPlanningSearchRetentionAndBoundaries:
    async def test_search_filters_pagination_tenant_and_envelope(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve()
        goals = [
            "阿尔法催化剂温度优化规划",
            "贝塔膜分离压力条件规划",
            "伽马电池循环寿命实验规划",
        ]
        published: list[dict[str, Any]] = []
        async with h.client() as client:
            for index, goal in enumerate(goals):
                report = h.report(goal=goal)
                report["parameters"] = {"temp_k": 300.5 + index * 0.01}
                with psycopg.connect(h.db.admin_dsn()) as conn:
                    conn.execute(
                        "UPDATE session.tool_call SET input = %s::jsonb "
                        "WHERE tool_call_id = 'tc-solve-1'",
                        (json.dumps({"params": report["parameters"]}),),
                    )
                # metric stays 1.25 and parameters match row input
                res = await client.call_tool(
                    _SUBMIT, {"report": report, "operation_id": f"op-search-{index}"}
                )
                out = SubmitExperimentPlanningReportOutput.model_validate(res.structured_content)
                assert out.published is True, out.reason
                published.append(res.structured_content)
                await asyncio.sleep(0.02)

            # A failed submission and a validate_only record must not appear in search.
            bad_sub = await client.call_tool(
                _SUBMIT,
                {
                    "report": h.report(
                        goal="未通过的失败报告",
                        run_refs=[h.cite("tc-missing", run_id="run-x")],
                        quoted_metrics=[h.metric("tc-missing", run_id="run-x")],
                    )
                },
            )
            assert bad_sub.structured_content["published"] is False
            val = await client.call_tool(_VALIDATE, {"report": h.report(goal="预检草稿报告")})
            assert val.structured_content["ok"] is True
            assert h.counts() == (5, 3)

            first = await client.call_tool(_SEARCH, {"limit": 2, "offset": 0})
            assert first.is_error is False
            env1 = ToolResultEnvelope.model_validate(first.structured_content)
            assert env1.declarations == []
            data1 = env1.data
            assert data1["ok"] is True and data1["total"] == 3
            assert len(data1["items"]) == 2

            second = await client.call_tool(_SEARCH, {"limit": 2, "offset": 2})
            data2 = ToolResultEnvelope.model_validate(second.structured_content).data
            assert data2["total"] == 3 and len(data2["items"]) == 1
            page_ids = [item["artifact_id"] for item in data1["items"] + data2["items"]]
            assert len(set(page_ids)) == 3

            all_items = data1["items"] + data2["items"]
            times = [item["created_at"] for item in all_items]
            assert times == sorted(times, reverse=True)
            item0 = all_items[0]
            assert {
                "report_id",
                "artifact_id",
                "title",
                "goal",
                "validation_status",
                "rule_set_version",
                "created_at",
                "artifact_card",
            } <= set(item0)
            assert item0["validation_status"] == "passed"
            by_id = {c["artifact_id"]: c for c in [p["artifact_card"] for p in published]}
            assert item0["artifact_card"] == by_id[item0["artifact_id"]]
            for item in all_items:
                assert "预检草稿" not in item["goal"] and "未通过" not in item["goal"]

            # Keyword query on goal/title.
            q = await client.call_tool(_SEARCH, {"query": "膜分离压力"})
            q_data = ToolResultEnvelope.model_validate(q.structured_content).data
            assert q_data["total"] == 1
            assert q_data["items"][0]["goal"] == goals[1]

            # Exact artifact_id lookup.
            target = published[0]["artifact_card"]
            by_aid = await client.call_tool(_SEARCH, {"artifact_id": target["artifact_id"]})
            aid_data = ToolResultEnvelope.model_validate(by_aid.structured_content).data
            assert aid_data["total"] == 1
            assert aid_data["items"][0]["artifact_card"] == target

            # Invalid pagination returns INVALID_INPUT envelope.
            for args in ({"limit": 0}, {"limit": 51}, {"offset": -1}):
                bad = await client.call_tool(_SEARCH, args)
                assert bad.is_error is False
                err = MCPErrorEnvelope.model_validate(bad.structured_content)
                assert err.error.code.value == "INVALID_INPUT"

        # Viewer can search; other tenant sees zero items.
        async with h.client(h.token(role="viewer")) as vc:
            vres = await vc.call_tool(_SEARCH, {})
            assert ToolResultEnvelope.model_validate(vres.structured_content).data["total"] == 3
        async with h.client(h.token(tenant_id=str(uuid4()), include_session=False)) as oc:
            ores = await oc.call_tool(_SEARCH, {})
            odata = ToolResultEnvelope.model_validate(ores.structured_content).data
            assert odata == {"ok": True, "items": [], "total": 0}

    async def test_session_deletion_preserves_evidence_and_authoritative_readback(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        h.seed_solve()
        async with h.client() as client:
            sub = await client.call_tool(
                _SUBMIT, {"report": h.report(), "operation_id": "op-retention"}
            )
            out = SubmitExperimentPlanningReportOutput.model_validate(sub.structured_content)
            assert out.published is True and out.artifact_card is not None
            card_model = out.artifact_card
            validation_id = out.validation.validation_id

        # AuthoritativeArtifactValidation via real no-session service token HTTP fetch.

        authorizer = PlanningHttpValidationAuthorizer(h.server.base_url, SECRET)
        verifier = AuthoritativeArtifactValidation(authorizer)
        verified = await asyncio.to_thread(
            verifier.verify,
            UUID(h.tenant_id),
            "experiment_planning_report",
            card_model,
        )
        assert verified.payload == card_model.payload
        assert verified.report == card_model.validation

        # Cross-tenant AuthoritativeArtifactValidation is rejected.
        with pytest.raises(InvalidArtifactInput):
            await asyncio.to_thread(
                verifier.verify,
                UUID(str(uuid4())),
                "experiment_planning_report",
                card_model,
            )

        # Deleting the session cascades session.tool_call, never planning tables.
        with psycopg.connect(h.db.admin_dsn()) as conn, conn.transaction():
            conn.execute("DELETE FROM session.tool_call WHERE session_id = %s", (h.session_id,))
            conn.execute("DELETE FROM session.session WHERE id = %s", (h.session_id,))
        with psycopg.connect(h.db.admin_dsn()) as conn:
            tc_left = conn.execute(
                "SELECT count(*) FROM session.tool_call WHERE session_id = %s", (h.session_id,)
            ).fetchone()[0]
            sub_rows = conn.execute(
                "SELECT evidence_snapshot, evidence_hash FROM mcp_planning.report_submission "
                "WHERE submission_kind = 'submit'"
            ).fetchall()
            pub_count = conn.execute(
                "SELECT count(*) FROM mcp_planning.report_publication"
            ).fetchone()[0]
        assert tc_left == 0
        assert pub_count == 1 and len(sub_rows) == 1

        snapshots, evidence_hash = sub_rows[0]
        digest = hashlib.sha256(
            json.dumps(
                snapshots, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        assert evidence_hash == f"sha256:{digest}"
        assert snapshots[0]["tool_call_id"] == "tc-solve-1"
        assert snapshots[0]["run_id"] == "run-1"
        assert snapshots[0]["metrics"]["yield_rate"] == 1.25

        async with h.client(
            h.token(user_id="control-plane-validation", include_session=False)
        ) as service_client:
            read = await service_client.call_tool(_GET_REPORT, {"validation_id": validation_id})
            assert read.structured_content["artifact_card"] == card_model.model_dump(mode="json")

    def test_tool_catalog_and_module_boundaries_untouched(self) -> None:
        assert ToolCatalog.default().get("get_validation_report") is None

        src_root = SERVICE_ROOT / "src" / "planning"
        for path in src_root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "numerical_run" not in text, f"{path} touches numerical_run"
            assert "ToolCatalog" not in text, f"{path} touches ToolCatalog"
            assert "StreamableHttpTransport" not in text
            assert "import httpx" not in text

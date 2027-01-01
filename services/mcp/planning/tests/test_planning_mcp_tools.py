from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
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
)

SECRET = "planning-tools-itest-secret-0123456789abcdef"
SERVICE_ROOT = Path(__file__).resolve().parents[1]

_SUBMIT = "submit_experiment_planning_report"
_SEARCH = "search_experiment_planning_reports"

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

    def metric(self, **overrides: Any) -> dict[str, Any]:
        base = {
            "name": "目标产物收率",
            "metric_key": "yield_rate",
            "value": 1.25,
            "unit": "1",
        }
        base.update(overrides)
        return base

    def counts(self) -> tuple[int, int]:
        with psycopg.connect(self.db.admin_dsn()) as conn:
            row = conn.execute(
                "SELECT "
                "(SELECT count(*) FROM mcp_planning.report_submission), "
                "(SELECT count(*) FROM mcp_planning.report_publication)"
            ).fetchone()
        assert row is not None
        return int(row[0]), int(row[1])

    @staticmethod
    def envelope_data(result: Any) -> dict[str, Any]:
        envelope = ToolResultEnvelope.model_validate(result.structured_content)
        assert envelope.declarations == []
        assert "sextans" not in (result.meta or {})
        return envelope.data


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
    async def test_submit_returns_plain_artifact_card_without_validation(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        async with h.client() as client:
            tools = {t.name for t in await client.list_tools()}
            assert tools == {_SUBMIT, _SEARCH}

            result = await client.call_tool(
                _SUBMIT, {"report": h.report(), "operation_id": "op-pass-1"}
            )
            assert result.is_error is False
            out = SubmitExperimentPlanningReportOutput.model_validate(
                PlanningToolHarness.envelope_data(result)
            )
            assert out.ok is True and out.published is True
            assert out.report_id is not None
            card_model = out.artifact_card
            assert card_model is not None
            assert str(card_model.artifact_id) == out.report_id
            assert card_model.artifact_type.value == "experiment_planning_report"
            assert card_model.validation is None
            assert card_model.validation_state.value == "unverified"
            data_card = PlanningToolHarness.envelope_data(result)["artifact_card"]
            assert data_card["validation"] is None
            rehydrated = ArtifactCard.model_validate(data_card)
            assert rehydrated == card_model

        assert h.counts() == (1, 1)

    async def test_submit_without_any_solve_record_still_publishes(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        async with h.client() as client:
            res = await client.call_tool(_SUBMIT, {"report": h.report()})
            assert res.is_error is False
            out = SubmitExperimentPlanningReportOutput.model_validate(
                PlanningToolHarness.envelope_data(res)
            )
            assert out.published is True
            assert out.artifact_card is not None
            assert out.artifact_card.validation is None
        assert h.counts() == (1, 1)


class TestPlanningSchemasAndPrecheck:
    async def test_tool_schemas_match_new_contract(self, harness: PlanningToolHarness) -> None:
        async with harness.client() as client:
            tools = {t.name: t for t in await client.list_tools()}
        assert set(tools) == {_SUBMIT, _SEARCH}
        schema = tools[_SUBMIT].input_schema
        assert schema["additionalProperties"] is False
        assert schema["required"] == ["report"]
        report_schema = schema["properties"]["report"]
        assert report_schema["additionalProperties"] is False
        assert set(report_schema["required"]) == {
            "goal",
            "model_rationale",
            "quoted_metrics",
        }
        props = report_schema["properties"]
        assert "run_refs" not in props
        assert "template_id" not in props
        assert "bill_of_materials" not in props
        metric_props = props["quoted_metrics"]["items"]["properties"]
        assert set(metric_props) == {"name", "metric_key", "value", "unit"}
        assert set(tools[_SEARCH].input_schema["properties"]) == {
            "query",
            "limit",
            "offset",
            "artifact_id",
        }
        assert "get_validation_report" not in tools
        assert "validate_experiment_planning_report" not in tools

    async def test_invalid_report_returns_invalid_input_without_persisting(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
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
                        "purpose": "旧字段不再接受",
                    }
                ]
            ),
            h.report(quoted_metrics=[{**h.metric(), "run_id": "run-1"}]),
            h.report(quoted_metrics=[{**h.metric(), "tool_call_id": "tc-solve-1"}]),
            h.report(
                quoted_metrics=[
                    h.metric(name="含非有限数", value=float("nan")),
                ]
            ),
        ]
        async with h.client() as client:
            for bad in bad_reports:
                res = await client.call_tool(_SUBMIT, {"report": bad})
                assert res.is_error is False
                err = MCPErrorEnvelope.model_validate(res.structured_content)
                assert err.error.code.value == "INVALID_INPUT"
                assert err.error.message.strip()
                assert "data" not in res.structured_content
        assert h.counts() == (0, 0)


class TestPlanningIdentityAndAuthorization:
    async def test_missing_session_claim_rejected(self, harness: PlanningToolHarness) -> None:
        h = harness
        token = h.token(include_session=False)
        async with h.client(token) as client:
            res = await client.call_tool(_SUBMIT, {"report": h.report()})
            assert res.is_error is False
            err = MCPErrorEnvelope.model_validate(res.structured_content)
            assert err.error.code.value == "INVALID_INPUT"
        assert h.counts() == (0, 0)

    async def test_viewer_can_search_but_cannot_submit(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        async with h.client() as client:
            ok = await client.call_tool(_SUBMIT, {"report": h.report()})
            assert PlanningToolHarness.envelope_data(ok)["ok"] is True
        async with h.client(h.token(role="viewer")) as viewer:
            forbidden = await viewer.call_tool(_SUBMIT, {"report": h.report()})
            assert forbidden.is_error is False
            ferr = MCPErrorEnvelope.model_validate(forbidden.structured_content)
            assert ferr.error.code.value == "FORBIDDEN"
            assert "data" not in forbidden.structured_content
            searched = await viewer.call_tool(_SEARCH, {})
            assert ToolResultEnvelope.model_validate(searched.structured_content).data["total"] == 1
        assert h.counts() == (1, 1)


class TestPlanningIdempotencyAndConcurrency:
    async def test_sequential_replay_and_conflict_and_concurrent_lock(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness

        async with h.client() as client:
            r1 = await client.call_tool(_SUBMIT, {"report": h.report(), "operation_id": "op-seq"})
            r2 = await client.call_tool(_SUBMIT, {"report": h.report(), "operation_id": "op-seq"})
            assert PlanningToolHarness.envelope_data(r1) == PlanningToolHarness.envelope_data(r2)
            assert PlanningToolHarness.envelope_data(r1)["published"] is True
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

        concurrent_body = h.report(goal="并发幂等验证：优化催化反应温度并提高目标产物收率")

        async def one_submit() -> dict[str, Any]:
            async with h.client() as c:
                res = await c.call_tool(
                    _SUBMIT, {"report": concurrent_body, "operation_id": "op-concurrent"}
                )
                assert res.is_error is False
                return PlanningToolHarness.envelope_data(res)

        results = await asyncio.gather(*(one_submit() for _ in range(24)))
        ids = {(r["submission_id"], r["report_id"]) for r in results}
        assert len(ids) == 1
        assert all(r["published"] is True for r in results)
        assert h.counts() == (2, 2)

        async def tenant_submit() -> dict[str, Any]:
            t_id = str(uuid4())
            s_id = str(uuid4())
            _seeder.seed_session(h.db, t_id, s_id, h.user_id)
            token = h.token(tenant_id=t_id, session_id=s_id)
            async with h.client(token) as c:
                res = await c.call_tool(
                    _SUBMIT, {"report": h.report(), "operation_id": "op-concurrent"}
                )
                return PlanningToolHarness.envelope_data(res)

        other_results = await asyncio.gather(*(tenant_submit() for _ in range(4)))
        assert all(r["published"] is True for r in other_results)
        assert len({r["report_id"] for r in other_results}) == 4
        assert h.counts() == (6, 6)


class TestPlanningSearchRetentionAndBoundaries:
    async def test_search_filters_pagination_tenant_and_envelope(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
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
                res = await client.call_tool(
                    _SUBMIT, {"report": report, "operation_id": f"op-search-{index}"}
                )
                out = SubmitExperimentPlanningReportOutput.model_validate(
                PlanningToolHarness.envelope_data(res)
            )
                assert out.published is True, out.reason
                published.append(PlanningToolHarness.envelope_data(res))
                await asyncio.sleep(0.02)

            # Invalid submission never appears in search.
            bad_sub = await client.call_tool(
                _SUBMIT,
                {
                    "report": h.report(
                        goal="未通过的失败报告",
                        quoted_metrics=[h.metric(run_id="run-x")],
                    )
                },
            )
            assert MCPErrorEnvelope.model_validate(bad_sub.structured_content).error.code.value == (
                "INVALID_INPUT"
            )
            assert h.counts() == (3, 3)

            first = await client.call_tool(_SEARCH, {"limit": 2, "offset": 0})
            assert first.is_error is False
            env1 = ToolResultEnvelope.model_validate(first.structured_content)
            assert env1.declarations == []
            assert "sextans" not in (first.meta or {})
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
            assert set(item0) == {
                "report_id",
                "artifact_id",
                "title",
                "goal",
                "created_at",
                "artifact_card",
            }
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

        # Other tenant sees zero items.
        async with h.client(h.token(tenant_id=str(uuid4()), include_session=False)) as oc:
            ores = await oc.call_tool(_SEARCH, {})
            odata = ToolResultEnvelope.model_validate(ores.structured_content).data
            assert odata == {"ok": True, "items": [], "total": 0}

    async def test_session_deletion_preserves_submission_and_publication(
        self, harness: PlanningToolHarness
    ) -> None:
        h = harness
        async with h.client() as client:
            sub = await client.call_tool(
                _SUBMIT, {"report": h.report(), "operation_id": "op-retention"}
            )
            out = SubmitExperimentPlanningReportOutput.model_validate(
                PlanningToolHarness.envelope_data(sub)
            )
            assert out.published is True and out.artifact_card is not None
            card_model = out.artifact_card

        with psycopg.connect(h.db.admin_dsn()) as conn, conn.transaction():
            conn.execute("DELETE FROM session.tool_call WHERE session_id = %s", (h.session_id,))
            conn.execute("DELETE FROM session.session WHERE id = %s", (h.session_id,))
        with psycopg.connect(h.db.admin_dsn()) as conn:
            sub_rows = conn.execute(
                "SELECT operation_id, reason, input_hash, payload "
                "FROM mcp_planning.report_submission"
            ).fetchall()
            pub_rows = conn.execute(
                "SELECT artifact_id, card, payload FROM mcp_planning.report_publication"
            ).fetchall()
        assert len(sub_rows) == 1 and len(pub_rows) == 1
        operation_id, reason, input_hash, sub_payload = sub_rows[0]
        assert operation_id == "op-retention"
        assert reason
        assert input_hash.startswith("sha256:")
        assert sub_payload["goal"] == h.report()["goal"]
        artifact_id, card, payload = pub_rows[0]
        assert str(artifact_id) == out.report_id
        assert card["artifact_id"] == str(artifact_id)
        assert payload == card_model.payload

        # Search still returns the publication after session deletion.
        async with h.client(h.token(include_session=False)) as client:
            found = await client.call_tool(_SEARCH, {"artifact_id": out.report_id})
            data = ToolResultEnvelope.model_validate(found.structured_content).data
            assert data["total"] == 1

    def test_tool_catalog_and_module_boundaries_untouched(self) -> None:
        catalog = ToolCatalog.default()
        assert catalog.get("get_validation_report") is None
        assert catalog.get("validate_experiment_planning_report") is None

        src_root = SERVICE_ROOT / "src" / "planning"
        for path in src_root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "numerical_run" not in text, f"{path} touches numerical_run"
            assert "ToolCatalog" not in text, f"{path} touches ToolCatalog"
            assert "StreamableHttpTransport" not in text
            assert "import httpx" not in text
            assert "session.tool_call" not in text, f"{path} reads session.tool_call"
            assert "tool_call" not in path.name

from __future__ import annotations

from copy import deepcopy
from typing import Any
from uuid import uuid4

from presentation_test_support import StaticSourceToolResultReader
from runtime.app.execution.interface_review import InterfacePresentationReview
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.presentation import (
    PlanningReportSourceRule,
    PresentationContext,
    PresentationRuleContext,
    SourceToolResult,
)
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    INTERFACE_TOOL_NAME,
    InterfaceDescriptor,
    PresentationDecision,
    ReviewDecision,
)


class DeterministicReportFixture:
    def payload(self) -> dict[str, Any]:
        return {
            "goal": "在目标温度窗口内最大化产物收率",
            "model_rationale": "基于当前会话正式数值求解建立的反应动力学模型",
            "parameters": {"temperature_c": 320.5},
            "quoted_metrics": [
                {
                    "name": "目标产物收率",
                    "metric_key": "yield_rate",
                    "value": 0.873,
                    "unit": "1",
                    "run_id": "run-9001",
                    "tool_call_id": "tc-solve-9001",
                }
            ],
            "objective_constraints": [
                {"name": "收率下限", "metric_key": "yield_rate", "target": 0.85, "tolerance": 0.02}
            ],
            "sections": [
                {"key": "plan", "title": "验证安排", "content": "开展三组平行实验验证模型预测"}
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-solve-9001",
                    "run_id": "run-9001",
                    "purpose": "提供目标产物收率的正式求解值",
                }
            ],
        }

    def card(self) -> dict[str, Any]:
        return {
            "artifact_id": "019b0000-0000-7000-8000-00000000ab01",
            "artifact_type": "experiment_planning_report",
            "title": "实验规划报告：收率窗口验证",
            "summary": "已核对正式求解结果的实验规划报告",
            "status": "pending_review",
            "revision": 1,
            "validation_state": "verified",
            "payload": self.payload(),
        }

    def submit_output(self, published: bool = True) -> dict[str, Any]:
        return {
            "ok": True,
            "data": {
                "published": published,
                "artifact_card": self.card() if published else None,
                "report_id": "rep-1" if published else None,
                "reason": "发布成功" if published else "核验未通过，未发布正式产物",
            },
        }

    def source(
        self,
        tool_call_id: str = "tc-submit-1",
        *,
        tool_name: str = "submit_experiment_planning_report",
        output: Any = None,
    ) -> SourceToolResult:
        return SourceToolResult(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            found=True,
            complete=True,
            truncated=False,
            output=self.submit_output() if output is None else output,
        )

    def descriptor(
        self, program: str | None = None, source_ids: list[str] | None = None
    ) -> dict[str, Any]:
        return {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program
            or (
                "root = Col([title, table])\n"
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], [["目标产物收率", 0.873]])'
            ),
            "source_tool_call_ids": (
                source_ids if source_ids is not None else ["tc-submit-1"]
            ),
        }

    def context(self) -> PresentationContext:
        return PresentationContext(
            tenant_id=str(uuid4()), user_id=str(uuid4()), session_id=str(uuid4())
        )


class TestPlanningReportDeterministicGate192:
    def build_stack(
        self, records: dict[str, SourceToolResult], *, classifier: Any = None
    ) -> tuple[Any, InterfacePresentationReview]:
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=StaticSourceToolResultReader(records, allow_default=False),
        )
        return gate, InterfacePresentationReview(gate)

    async def assert_all_bypass_paths(
        self,
        descriptor: dict[str, Any],
        records: dict[str, SourceToolResult],
        *,
        expect_allow: bool,
        expected_code: str | None = None,
    ) -> None:
        gate, human_gate = self.build_stack(records)
        args = {"descriptor": descriptor}
        ctx = DeterministicReportFixture().context()

        _d, outcome = await gate.review(args, ctx)
        if expect_allow:
            assert outcome.decision is PresentationDecision.ALLOW, outcome
            assert outcome.rule_tier == "allow"
        else:
            assert outcome.decision is PresentationDecision.DENY, outcome
            assert outcome.rule_tier == "hard_deny"
            assert outcome.reason
            if expected_code is not None:
                assert outcome.code == expected_code, outcome

        for recheck_args in (False, True):
            decision: dict[str, Any] = {
                "tool_call_id": "tc-gen-1",
                "tool_name": INTERFACE_TOOL_NAME,
                "args": {"descriptor": deepcopy(descriptor)},
                "decision": ReviewDecision.ALLOW.value,
                "reason": "自动审核通过",
                "rule": "presentation_gate",
                "presentation": {
                    "decision": PresentationDecision.ALLOW.value,
                    "reason": "分类器放行",
                    "rule_tier": "allow",
                    "classifier": "test-classifier",
                    "source_tool_call_ids": list(descriptor["source_tool_call_ids"]),
                },
            }
            await human_gate.recheck_after_gate(
                decision, ctx, recheck_args=recheck_args
            )
            if expect_allow:
                assert decision["decision"] == ReviewDecision.ALLOW.value, decision
                assert decision["presentation"]["decision"] == (
                    PresentationDecision.ALLOW.value
                )
            else:
                assert decision["decision"] == ReviewDecision.DENY.value, decision
                assert decision["presentation"]["decision"] == (
                    PresentationDecision.DENY.value
                )
                assert decision["presentation"]["rule_tier"] == "hard_deny"
                if expected_code is not None:
                    assert decision["code"] == expected_code, decision

    async def test_valid_report_body_allows_without_llm_and_after_human_gate(self) -> None:
        fixture = DeterministicReportFixture()
        rich_program = (
            'root = Col([title, params, metrics, notes])\n'
            'title = Title("实验规划报告正文")\n'
            'params = Table(["参数", "数值"], [["temperature_c", 320.5]])\n'
            'metrics = Table(["指标", "数值", "目标", "容差"], '
            '[["目标产物收率", 0.873, 0.85, 0.02]])\n'
            'notes = Col([\n'
            '  Text("在目标温度窗口内最大化产物收率"),\n'
            '  Text("开展三组平行实验验证模型预测"),\n'
            '  Text("来源编号 tc-solve-9001，运行 run-9001")\n'
            '])'
        )
        for program in (None, rich_program):
            await self.assert_all_bypass_paths(
                fixture.descriptor(program),
                {"tc-submit-1": fixture.source()},
                expect_allow=True,
            )

    async def test_multiple_sources_and_duplicate_ids_denied_on_both_paths(self) -> None:
        fixture = DeterministicReportFixture()
        records = {
            "tc-submit-1": fixture.source("tc-submit-1"),
            "tc-submit-2": fixture.source("tc-submit-2"),
        }
        for ids in (["tc-submit-1", "tc-submit-2"], ["tc-submit-1", "tc-submit-1"]):
            await self.assert_all_bypass_paths(
                fixture.descriptor(source_ids=ids),
                records,
                expect_allow=False,
                expected_code="PLANNING_REPORT_SOURCE_COUNT_INVALID",
            )

    async def test_missing_source_denied_on_both_paths(self) -> None:
        fixture = DeterministicReportFixture()
        await self.assert_all_bypass_paths(
            fixture.descriptor(source_ids=[]),
            {},
            expect_allow=False,
            expected_code="SOURCE_ANNOTATION_MISSING",
        )
        await self.assert_all_bypass_paths(
            fixture.descriptor(source_ids=["tc-never-archived"]),
            {},
            expect_allow=False,
            expected_code="SOURCE_RECORD_MISSING",
        )

    async def test_non_submit_sources_denied_even_with_planning_report_body(self) -> None:
        fixture = DeterministicReportFixture()
        non_submit_cases = [
            (
                "tc-solve",
                fixture.source(
                    "tc-solve",
                    tool_name="solve_model",
                    output={"ok": True, "run_status": "succeeded", "metrics": {"y": 0.873}},
                ),
            ),
            (
                "tc-validate",
                fixture.source(
                    "tc-validate",
                    tool_name="validate_experiment_planning_report",
                    output={"ok": True, "data": {"passed": True, "artifact_card": fixture.card()}},
                ),
            ),
            (
                "tc-search",
                fixture.source(
                    "tc-search",
                    tool_name="search_experiment_planning_reports",
                    output={"ok": True, "data": {"items": [{"artifact_card": fixture.card()}]}},
                ),
            ),
        ]
        for source_id, record in non_submit_cases:
            await self.assert_all_bypass_paths(
                fixture.descriptor(source_ids=[source_id]),
                {source_id: record},
                expect_allow=False,
                expected_code="PLANNING_REPORT_SOURCE_NOT_SUBMIT",
            )

    async def test_non_submit_source_with_explicit_report_title_denied(self) -> None:
        fixture = DeterministicReportFixture()
        program = (
            'root = Col([title, table])\n'
            'title = Title("实验规划报告")\n'
            'table = Table(["指标", "数值"], [["目标产物收率", 0.873]])'
        )
        await self.assert_all_bypass_paths(
            fixture.descriptor(program, ["tc-query"]),
            {
                "tc-query": fixture.source(
                    "tc-query", tool_name="search_compounds", output={"ok": True, "items": []}
                )
            },
            expect_allow=False,
            expected_code="PLANNING_REPORT_SOURCE_NOT_SUBMIT",
        )

    async def test_published_false_and_missing_card_denied_on_both_paths(self) -> None:
        fixture = DeterministicReportFixture()
        unpublished_program = (
            'root = Col([title, badge, table])\n'
            'title = Title("实验规划数据")\n'
            'badge = Badge("已发布")\n'
            'table = Table(["指标", "数值"], [["目标产物收率", 0.873]])'
        )
        await self.assert_all_bypass_paths(
            fixture.descriptor(unpublished_program),
            {"tc-submit-1": fixture.source(output=fixture.submit_output(published=False))},
            expect_allow=False,
            expected_code="PLANNING_REPORT_NOT_PUBLISHED",
        )
        broken_card_output = fixture.submit_output()
        broken_card_output["data"]["artifact_card"] = {
            "artifact_type": "experiment_plan",
            "payload": fixture.payload(),
        }
        await self.assert_all_bypass_paths(
            fixture.descriptor(),
            {"tc-submit-1": fixture.source(output=broken_card_output)},
            expect_allow=False,
            expected_code="PLANNING_REPORT_CARD_MISSING",
        )

    async def test_tampered_numbers_in_table_and_prose_denied(self) -> None:
        fixture = DeterministicReportFixture()
        tampered_programs = [
            (
                'root = Col([title, table])\n'
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], [["目标产物收率", 0.87]])'
            ),
            (
                'root = Col([title, table])\n'
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], [["目标产物收率", "0.874"]])'
            ),
            (
                'root = Col([title, table, prose])\n'
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], [["目标产物收率", 0.873]])\n'
                'prose = Text("实测目标产物收率达到 0.9，表现极佳")'
            ),
            (
                'root = Col([title, table])\n'
                'title = Title("实验规划数据")\n'
                'table = Table(["参数", "数值"], [["temperature_c", 321.0]])'
            ),
            (
                'root = Col([title, table, ref])\n'
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], [["目标产物收率", 0.873]])\n'
                'ref = Text("数据来源运行 run-7777")'
            ),
        ]
        for program in tampered_programs:
            await self.assert_all_bypass_paths(
                fixture.descriptor(program),
                {"tc-submit-1": fixture.source()},
                expect_allow=False,
                expected_code="PLANNING_REPORT_VALUE_MISMATCH",
            )

    async def test_unprovable_expressions_and_invalid_payload_denied(self) -> None:
        fixture = DeterministicReportFixture()
        unprovable_programs = [
            (
                'root = Col([title, table])\n'
                'title = Title("实验规划数据")\n'
                'rate = 0.87 + 0.003\n'
                'table = Table(["指标", "数值"], [["目标产物收率", rate]])'
            ),
            (
                'root = Col([title, table])\n'
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], [["目标产物收率", unbound_rate]])'
            ),
            (
                'root = Col([title, note])\n'
                'title = Title("实验规划数据")\n'
                'note = Text(unresolved_text)'
            ),
            (
                'root = Col([title, table])\n'
                'title = Title("实验规划数据")\n'
                'table = Table(["指标", "数值"], rows_ref)'
            ),
        ]
        for program in unprovable_programs:
            await self.assert_all_bypass_paths(
                fixture.descriptor(program),
                {"tc-submit-1": fixture.source()},
                expect_allow=False,
                expected_code="PLANNING_REPORT_BODY_UNPROVABLE",
            )

        invalid_payload_output = fixture.submit_output()
        invalid_payload_output["data"]["artifact_card"]["payload"]["quoted_metrics"] = []
        await self.assert_all_bypass_paths(
            fixture.descriptor(),
            {"tc-submit-1": fixture.source(output=invalid_payload_output)},
            expect_allow=False,
            expected_code="PLANNING_REPORT_PAYLOAD_INVALID",
        )

    async def test_forged_native_status_and_controls_denied(self) -> None:
        fixture = DeterministicReportFixture()
        base_table = 'table = Table(["指标", "数值"], [["目标产物收率", 0.873]])'
        for extra in (
            'badge = Badge("已发布")',
            'badge = Badge("核验通过")',
            'prose = Text("本报告确定性核验结论为通过")',
            'action = Button("确认产物")',
            'action = Button("导出 PDF")',
        ):
            extra_name = extra.split(" = ")[0]
            program = (
                f'root = Col([title, table, {extra_name}])\n'
                f'title = Title("数据正文")\n{base_table}\n{extra}'
            )
            await self.assert_all_bypass_paths(
                fixture.descriptor(program),
                {"tc-submit-1": fixture.source()},
                expect_allow=False,
                expected_code="PLANNING_REPORT_NATIVE_STATE_FORBIDDEN",
            )

    async def test_non_report_interfaces_keep_existing_allow_behavior(self) -> None:
        fixture = DeterministicReportFixture()
        program = (
            'root = Col([title, table])\n'
            'title = Title("分子性质查询结果")\n'
            'table = Table(["性质", "数值"], [["熔点", 180]])'
        )
        descriptor = fixture.descriptor(program, ["tc-query"])
        records = {
            "tc-query": fixture.source(
                "tc-query",
                tool_name="search_compounds",
                output={"ok": True, "results": [{"mp": 180}]},
            )
        }
        gate, human_gate = self.build_stack(records)
        ctx = fixture.context()
        _d, outcome = await gate.review({"descriptor": descriptor}, ctx)
        assert outcome.decision is PresentationDecision.ALLOW
        _rd, recheck_outcome = await gate.recheck({"descriptor": descriptor}, ctx)
        assert recheck_outcome is None

    async def test_direct_rule_class_is_public_and_implements_source_protocol(self) -> None:
        rule = PlanningReportSourceRule()
        fixture = DeterministicReportFixture()
        descriptor = InterfaceDescriptor.model_validate(fixture.descriptor())
        base = fixture.context()
        context = PresentationContext(
            tenant_id=base.tenant_id,
            user_id=base.user_id,
            session_id=base.session_id,
            source_results=(fixture.source(),),
        )
        violation = await rule.check(
            descriptor,
            PresentationRuleContext(spec=InterfaceLibrary.default(), presentation=context),
        )
        assert violation is None

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from planning.application.reporting.model import (
    PlanVerificationContext,
    PlanVerificationPolicy,
    RunLogRecord,
)
from sextans.contracts import ValidationReport
from sextans.contracts.artifacts import ExperimentPlanningReportPayload

TENANT_A = str(uuid4())
TENANT_B = str(uuid4())
SESSION_A = str(uuid4())
SESSION_OTHER = str(uuid4())

FORBIDDEN_MESSAGE_TOKENS = (
    "MCP",
    "mcp",
    "numerics",
    "planning",
    "sandbox-bash",
    "solve_model",
    "Bash",
    "get_run_result",
    "ToolCall",
    "Agent",
    "Skill",
    "LLM",
    "HITL",
)


class TestPlanVerificationPolicy:
    def context(self, **overrides: Any) -> PlanVerificationContext:
        values: dict[str, Any] = {
            "tenant_id": TENANT_A,
            "session_id": SESSION_A,
            "validation_id": str(uuid4()),
        }
        values.update(overrides)
        return PlanVerificationContext(**values)

    def payload(self, **overrides: Any) -> ExperimentPlanningReportPayload:
        values: dict[str, Any] = {
            "goal": "验证模型吸附能是否落在实验窗口内",
            "model_rationale": "基于密度泛函近似与局域交换关联泛函建立吸附模型",
            "parameters": {"xc_scale": 1.0},
            "quoted_metrics": [
                {
                    "name": "吸附自由能",
                    "metric_key": "ads_free_energy",
                    "value": 1.25,
                    "unit": "eV",
                    "run_id": "run-1",
                    "tool_call_id": "tc-1",
                }
            ],
            "run_refs": [
                {"tool_call_id": "tc-1", "run_id": "run-1", "purpose": "提供吸附自由能基准"}
            ],
            "objective_constraints": [
                {
                    "name": "吸附能窗口",
                    "metric_key": "ads_free_energy",
                    "target": 1.25,
                    "tolerance": 0.05,
                }
            ],
        }
        values.update(overrides)
        return ExperimentPlanningReportPayload.model_validate(values)

    def solve_row(self, **overrides: Any) -> RunLogRecord:
        values: dict[str, Any] = {
            "tool_call_id": "tc-1",
            "tenant_id": TENANT_A,
            "session_id": SESSION_A,
            "tool_name": "solve_model",
            "mcp_server": "numerics",
            "status": "success",
            "review_result": "allow",
            "input": {"code": "print(1)", "params": {"xc_scale": 1.0}},
            "output": {
                "run_status": "succeeded",
                "run_id": "run-1",
                "params": {"xc_scale": 1.0},
                "metrics": {"ads_free_energy": 1.25},
            },
        }
        values.update(overrides)
        return RunLogRecord(**values)

    def assert_valid_report(self, report: ValidationReport, passed: bool) -> None:
        roundtrip = ValidationReport.model_validate(report.model_dump(mode="json"))
        assert roundtrip == report
        assert report.passed is passed
        assert report.domain == "experiment_planning_report"
        assert report.rule_set_version == "experiment-planning.evaluator-v1"
        assert report.implementation_version == "experiment-planning.policy-v1"
        assert report.scope.domain == "实验规划报告"
        assert report.scope.covered
        assert report.scope.limitations
        assert report.scope.required_inputs
        for issue in (*report.violations, *report.warnings, *report.indeterminate):
            assert issue.kind in {"violation", "warning", "indeterminate"}
            assert issue.rule_key
            for token in FORBIDDEN_MESSAGE_TOKENS:
                assert token not in issue.message, (token, issue.message)

    def codes(self, issues: list[Any]) -> set[str]:
        return {issue.code for issue in issues}

    def test_formal_solve_succeeded_passes(self) -> None:
        report = PlanVerificationPolicy().evaluate(
            self.payload(), [self.solve_row()], self.context()
        )
        self.assert_valid_report(report, True)
        assert report.status == "passed"
        assert report.violations == []
        assert report.indeterminate == []
        assert report.warnings == []

    def test_empty_objective_constraints_pass_with_warning(self) -> None:
        report = PlanVerificationPolicy().evaluate(
            self.payload(objective_constraints=[]), [self.solve_row()], self.context()
        )
        self.assert_valid_report(report, True)
        assert report.status == "passed_with_warnings"
        assert "no_objective_constraints_declared" in self.codes(report.warnings)

    def test_bash_reference_fails_with_informal_reason_without_codenames(self) -> None:
        bash_row = self.solve_row(
            tool_name="Bash",
            mcp_server="sandbox-bash",
            output={
                "exploratory": True,
                "kind": "draft_smoke",
                "metrics": {"ads_free_energy": 1.25},
            },
        )
        report = PlanVerificationPolicy().evaluate(self.payload(), [bash_row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "bash_not_formal_evidence" in self.codes(report.violations)
        messages = " ".join(issue.message for issue in report.violations)
        assert "非正式求解记录" in messages
        assert "Bash" not in messages

    def test_mcp_server_sandbox_bash_marker_also_rejected_as_draft(self) -> None:
        bash_row = self.solve_row(tool_name="run_script", mcp_server="sandbox-bash")
        report = PlanVerificationPolicy().evaluate(self.payload(), [bash_row], self.context())
        assert report.status == "failed"
        assert "bash_not_formal_evidence" in self.codes(report.violations)

    def test_cross_session_reference_fails_without_echoing_output(self) -> None:
        other_row = self.solve_row(
            session_id=SESSION_OTHER,
            output={
                "run_status": "succeeded",
                "run_id": "run-1",
                "metrics": {"secret_value": 999.9},
            },
        )
        report = PlanVerificationPolicy().evaluate(self.payload(), [other_row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "cross_session_reference" in self.codes(report.violations)
        assert "secret_value" not in str(report.violations[0].message)
        assert "999.9" not in str(report.violations[0].message)

    def test_missing_run_log_is_indeterminate_with_retry_reason(self) -> None:
        report = PlanVerificationPolicy().evaluate(self.payload(), [], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "indeterminate"
        assert report.indeterminate[0].code == "run_log_not_found"
        assert report.indeterminate[0].kind == "indeterminate"
        assert (
            "稍后重试" in report.indeterminate[0].message
            or "重试" in report.indeterminate[0].message
        )

    def test_cross_tenant_row_not_leaked_and_indeterminate(self) -> None:
        cross_tenant = self.solve_row(tenant_id=TENANT_B)
        report = PlanVerificationPolicy().evaluate(self.payload(), [cross_tenant], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "indeterminate"
        assert report.indeterminate[0].code == "run_log_not_found"

    @pytest.mark.parametrize("output", [None, {"pending": True, "run_status": "running"}])
    def test_pending_row_is_indeterminate(self, output: dict[str, Any] | None) -> None:
        pending_row = self.solve_row(status="pending", output=output, review_result="allow")
        report = PlanVerificationPolicy().evaluate(self.payload(), [pending_row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "indeterminate"
        assert "solve_still_running" in self.codes(report.indeterminate)
        assert report.indeterminate[0].kind == "indeterminate"

    def test_cross_tenant_evidence_over_http_sql_filter_cannot_be_satisfied_by_other_tenant(
        self,
    ) -> None:
        policy = PlanVerificationPolicy()
        report = policy.evaluate(self.payload(), [], self.context(tenant_id=TENANT_B))
        assert report.status == "indeterminate"
        assert report.indeterminate[0].code == "run_log_not_found"

    def test_escalate_review_result_is_accepted_as_non_deny(self) -> None:
        report = PlanVerificationPolicy().evaluate(
            self.payload(), [self.solve_row(review_result="escalate")], self.context()
        )
        assert report.status == "passed"

    @pytest.mark.parametrize(
        "tool_name,mcp_server", [("get_run_result", "numerics"), ("other_tool", "other")]
    )
    def test_non_formal_tools_rejected(self, tool_name: str, mcp_server: str) -> None:
        row = self.solve_row(tool_name=tool_name, mcp_server=mcp_server)
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "non_formal_evidence" in self.codes(report.violations)
        assert "非正式求解记录" in report.violations[0].message

    @pytest.mark.parametrize("review", ["deny", None, ""])
    def test_denied_or_unapproved_review_failed(self, review: str | None) -> None:
        row = self.solve_row(
            review_result=review, status="error" if review == "deny" else "success"
        )
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        assert report.status == "failed"
        assert "unapproved_solve_record" in self.codes(report.violations)

    @pytest.mark.parametrize("status", ["error", "timeout", "denied", "cancelled"])
    def test_unsuccessful_tool_call_status_failed(self, status: str) -> None:
        row = self.solve_row(status=status)
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "solve_call_not_succeeded" in self.codes(report.violations)

    @pytest.mark.parametrize(
        "status,output",
        [
            ("success", None),
            ("success", {"run_status": "queued"}),
            ("success", {"run_status": "running", "metrics": {"ads_free_energy": 1.25}}),
            ("success", {"run_id": "run-1"}),
        ],
    )
    def test_non_terminal_run_statuses_indeterminate(self, status: str, output: Any) -> None:
        row = self.solve_row(status=status, output=output)
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "indeterminate"
        assert "solve_still_running" in self.codes(report.indeterminate)
        assert "metric_not_found" not in self.codes(report.violations)

    @pytest.mark.parametrize("run_status,label", [("failed", "求解失败"), ("timeout", "计算超时")])
    def test_failed_or_timeout_run_status_failed(self, run_status: str, label: str) -> None:
        row = self.solve_row(
            output={
                "run_status": run_status,
                "run_id": "run-1",
                "metrics": None,
                "error_message": "迭代求解未收敛",
            }
        )
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "run_not_succeeded" in self.codes(report.violations)
        assert "迭代求解未收敛" in report.violations[0].message

    def test_run_id_mismatch_failed(self) -> None:
        row = self.solve_row(
            output={
                "run_status": "succeeded",
                "run_id": "run-other",
                "metrics": {"ads_free_energy": 1.25},
            }
        )
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "run_id_mismatch" in self.codes(report.violations)

    @pytest.mark.parametrize("inp", [{}, None, {"code": "x"}, {"code": "x", "params": None}])
    def test_empty_or_missing_input_params_falls_back_with_warning(self, inp: Any) -> None:
        row = self.solve_row(input=inp)
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, True)
        assert report.status == "passed_with_warnings"
        assert "run_input_projection_incomplete" in self.codes(report.warnings)
        assert report.input["parameters"] == {"xc_scale": 1.0}

    def test_fallback_params_still_enforced_for_parameter_mismatch(self) -> None:
        row = self.solve_row(
            input={},
            output={
                "run_status": "succeeded",
                "run_id": "run-1",
                "params": {"xc_scale": 2.0},
                "metrics": {"ads_free_energy": 1.25},
            },
        )
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "parameter_mismatch" in self.codes(report.violations)
        assert "run_input_projection_incomplete" in self.codes(report.warnings)

    def test_parameter_not_declared_in_run_is_warning_without_rewriting(self) -> None:
        declared = {"xc_scale": 1.0, "k_mesh_cutoff": 450.0}
        report = PlanVerificationPolicy().evaluate(
            self.payload(parameters=declared), [self.solve_row()], self.context()
        )
        self.assert_valid_report(report, True)
        assert report.status == "passed_with_warnings"
        assert "parameter_not_declared_in_run" in self.codes(report.warnings)
        assert report.input["parameters"] == declared

    def test_empty_parameters_do_not_downgrade_or_fail(self) -> None:
        report = PlanVerificationPolicy().evaluate(
            self.payload(parameters={}), [self.solve_row()], self.context()
        )
        self.assert_valid_report(report, True)
        assert report.status == "passed"
        assert all(not i.code.startswith("parameter") for i in report.warnings)
        assert any("不证明" in item or "物理" in item for item in report.scope.limitations)

    @pytest.mark.parametrize(
        "declared,actual,expected_status",
        [
            (1.000001, 1.0, "passed"),
            (0.999999, 1.0, "passed"),
            (1.0000011, 1.0, "failed"),
            (0.9999989, 1.0, "failed"),
            (1000001.0, 1000000.0, "passed"),
            (1000001.001, 1000000.0, "failed"),
        ],
    )
    def test_parameter_decimal_tolerance_boundaries(
        self, declared: float, actual: float, expected_status: str
    ) -> None:
        row = self.solve_row(
            input={"params": {"xc_scale": actual}},
            output={
                "run_status": "succeeded",
                "run_id": "run-1",
                "params": {"xc_scale": actual},
                "metrics": {"ads_free_energy": 1.25},
            },
        )
        report = PlanVerificationPolicy().evaluate(
            self.payload(parameters={"xc_scale": declared}), [row], self.context()
        )
        assert report.status == expected_status, report.violations
        if expected_status == "failed":
            assert "parameter_mismatch" in self.codes(report.violations)

    def test_quoted_metric_tolerance_boundary_and_mismatch(self) -> None:
        ok_row = self.solve_row(
            output={
                "run_status": "succeeded",
                "run_id": "run-1",
                "params": {"xc_scale": 1.0},
                "metrics": {"ads_free_energy": 1.0},
            }
        )
        ok = PlanVerificationPolicy().evaluate(
            self.payload(
                quoted_metrics=[
                    {
                        "name": "吸附能",
                        "metric_key": "ads_free_energy",
                        "value": 1.000001,
                        "unit": "eV",
                        "run_id": "run-1",
                        "tool_call_id": "tc-1",
                    }
                ],
                objective_constraints=[
                    {
                        "name": "吸附能窗口",
                        "metric_key": "ads_free_energy",
                        "target": 1.0,
                        "tolerance": 0.05,
                    }
                ],
            ),
            [ok_row],
            self.context(),
        )
        assert ok.status == "passed"
        bad = PlanVerificationPolicy().evaluate(
            self.payload(
                quoted_metrics=[
                    {
                        "name": "吸附能",
                        "metric_key": "ads_free_energy",
                        "value": 1.01,
                        "unit": "eV",
                        "run_id": "run-1",
                        "tool_call_id": "tc-1",
                    }
                ]
            ),
            [self.solve_row()],
            self.context(),
        )
        self.assert_valid_report(bad, False)
        assert "quoted_metric_mismatch" in self.codes(bad.violations)

    @pytest.mark.parametrize(
        "metrics", [{}, {"ads_free_energy": "1.25"}, {"ads_free_energy": True}]
    )
    def test_missing_or_invalid_metric_value_fails_metric_not_found(
        self, metrics: dict[str, Any]
    ) -> None:
        row = self.solve_row(
            output={
                "run_status": "succeeded",
                "run_id": "run-1",
                "params": {"xc_scale": 1.0},
                "metrics": metrics,
            }
        )
        report = PlanVerificationPolicy().evaluate(self.payload(), [row], self.context())
        self.assert_valid_report(report, False)
        assert "metric_not_found" in self.codes(report.violations)

    def test_objective_constraint_decimal_boundary_and_custom_target(self) -> None:
        row = self.solve_row(
            output={
                "run_status": "succeeded",
                "run_id": "run-1",
                "params": {"xc_scale": 1.0},
                "metrics": {"ads_free_energy": 1.3},
            }
        )
        boundary = PlanVerificationPolicy().evaluate(
            self.payload(
                quoted_metrics=[
                    {
                        "name": "吸附能",
                        "metric_key": "ads_free_energy",
                        "value": 1.3,
                        "unit": "eV",
                        "run_id": "run-1",
                        "tool_call_id": "tc-1",
                    }
                ],
                objective_constraints=[
                    {
                        "name": "窗口",
                        "metric_key": "ads_free_energy",
                        "target": 1.2,
                        "tolerance": 0.1,
                    }
                ],
            ),
            [row],
            self.context(),
        )
        assert boundary.status == "passed", boundary.violations

        custom_row = self.solve_row(
            output={
                "run_status": "succeeded",
                "run_id": "run-1",
                "params": {"xc_scale": 1.0},
                "metrics": {"band_gap": 17.75},
            }
        )
        custom_ok = PlanVerificationPolicy().evaluate(
            self.payload(
                quoted_metrics=[
                    {
                        "name": "带隙",
                        "metric_key": "band_gap",
                        "value": 17.75,
                        "unit": "eV",
                        "run_id": "run-1",
                        "tool_call_id": "tc-1",
                    }
                ],
                objective_constraints=[
                    {
                        "name": "带隙目标",
                        "metric_key": "band_gap",
                        "target": 17.5,
                        "tolerance": 0.25,
                    }
                ],
            ),
            [custom_row],
            self.context(),
        )
        assert custom_ok.status == "passed"
        custom_fail = PlanVerificationPolicy().evaluate(
            self.payload(
                quoted_metrics=[
                    {
                        "name": "带隙",
                        "metric_key": "band_gap",
                        "value": 17.75,
                        "unit": "eV",
                        "run_id": "run-1",
                        "tool_call_id": "tc-1",
                    }
                ],
                objective_constraints=[
                    {"name": "带隙目标", "metric_key": "band_gap", "target": 17.5, "tolerance": 0.2}
                ],
            ),
            [custom_row],
            self.context(),
        )
        self.assert_valid_report(custom_fail, False)
        assert custom_fail.status == "failed"
        assert "objective_constraint_violated" in self.codes(custom_fail.violations)

    def test_priority_failed_beats_indeterminate_and_indeterminate_beats_warning(self) -> None:
        payload = self.payload(
            run_refs=[
                {"tool_call_id": "tc-1", "run_id": "run-1", "purpose": "草稿试跑"},
                {"tool_call_id": "tc-2", "run_id": "run-2", "purpose": "正式计算"},
            ],
            quoted_metrics=[
                {
                    "name": "吸附能",
                    "metric_key": "ads_free_energy",
                    "value": 1.25,
                    "unit": "eV",
                    "run_id": "run-1",
                    "tool_call_id": "tc-1",
                }
            ],
        )
        bash = self.solve_row(tool_name="Bash")
        missing = PlanVerificationPolicy().evaluate(payload, [bash], self.context())
        assert missing.status == "failed"
        assert missing.indeterminate and missing.violations

        mixed_payload = self.payload(
            run_refs=[
                {"tool_call_id": "tc-1", "run_id": "run-1", "purpose": "在途计算"},
                {"tool_call_id": "tc-3", "run_id": "run-3", "purpose": "参数投影不全的计算"},
            ],
            quoted_metrics=[
                {
                    "name": "吸附能",
                    "metric_key": "ads_free_energy",
                    "value": 1.25,
                    "unit": "eV",
                    "run_id": "run-3",
                    "tool_call_id": "tc-3",
                }
            ],
            objective_constraints=[],
        )
        warn_row2 = self.solve_row(
            tool_call_id="tc-3",
            input={},
            output={
                "run_status": "succeeded",
                "run_id": "run-3",
                "params": {"xc_scale": 1.0},
                "metrics": {"ads_free_energy": 1.25},
            },
        )
        pending1 = self.solve_row(tool_call_id="tc-1", status="pending", output=None)
        mixed = PlanVerificationPolicy().evaluate(
            mixed_payload, [pending1, warn_row2], self.context()
        )
        self.assert_valid_report(mixed, False)
        assert mixed.status == "indeterminate"
        assert mixed.warnings

    def test_non_finite_defense_never_raises_and_fails(self) -> None:
        broken = self.payload().model_copy(update={"parameters": {"xc_scale": float("nan")}})
        report = PlanVerificationPolicy().evaluate(broken, [self.solve_row()], self.context())
        self.assert_valid_report(report, False)
        assert report.status == "failed"
        assert "non_finite_value" in self.codes(report.violations)
        assert report.artifact_id is None

    def test_cited_tool_call_ids_deduplicated_across_refs_and_metrics(self) -> None:
        payload = self.payload()
        ids = PlanVerificationPolicy().cited_tool_call_ids(payload)
        assert ids == ["tc-1"]

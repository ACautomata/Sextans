from __future__ import annotations

import copy
import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    ArtifactCard,
    ArtifactPayloadError,
    ArtifactPayloadRules,
    ArtifactType,
    ArtifactValidationState,
    ExperimentPlanningReportPayload,
    ObjectiveConstraint,
    PlanningSection,
    QuotedMetric,
    RunReference,
    SchemaExporter,
    SubmitExperimentPlanningReportOutput,
    ValidateExperimentPlanningReportOutput,
    ValidationReport,
    ValidationScope,
    ValidationStatus,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class ExperimentPlanningFixtures:
    def sample_payload(self) -> dict:
        return {
            "goal": "验证催化模型目标自由能窗口",
            "model_rationale": "采用确定性势能面近似与显式吸附位点弛豫假设。",
            "parameters": {"temperature_k": 298.15, "coverage": 0.25},
            "quoted_metrics": [
                {
                    "name": "目标吸附自由能",
                    "metric_key": "adsorption_gibbs_ev",
                    "value": 4.21,
                    "unit": "eV",
                    "run_id": "run-001",
                    "tool_call_id": "tc-001",
                }
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-001",
                    "run_id": "run-001",
                    "purpose": "提供定稿模型的正式求解自由能结果",
                }
            ],
            "objective_constraints": [
                {
                    "name": "目标自由能窗口",
                    "metric_key": "adsorption_gibbs_ev",
                    "target": 4.2,
                    "tolerance": 0.05,
                }
            ],
            "sections": [
                {"key": "rationale", "title": "规划依据", "content": "基于实测自由能优化。"}
            ],
        }

    def valid_report(self, payload: dict | None = None, *, passed: bool = True) -> ValidationReport:
        body = payload if payload is not None else ExperimentPlanningReportPayload.model_validate(
            self.sample_payload()
        ).model_dump(mode="json")
        report_id = str(uuid4())
        base = ValidationReport(
            validation_id=str(uuid4()),
            domain="experiment_planning_report",
            status=ValidationStatus.PASSED if passed else ValidationStatus.FAILED,
            scope=ValidationScope(
                domain="实验规划报告",
                covered=["参数与引用指标一致性"],
                limitations=["不证明物理模型假设本身正确"],
                required_inputs=["正式求解运行记录"],
            ),
            input=body,
            input_hash=ValidationReport.canonical_hash(body),
            rule_set_version="experiment-planning.evaluator-v1",
            implementation_version="experiment-planning.policy-v1",
        )
        return base.bind_artifact(report_id, body) if passed else base

    def sample_card(self) -> ArtifactCard:
        payload = ExperimentPlanningReportPayload.model_validate(
            self.sample_payload()
        ).model_dump(mode="json")
        report = self.valid_report(payload)
        return ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
            title="实验规划报告",
            summary="正式求解支撑的实验规划",
            payload=payload,
            refs=[],
            revision=1,
            artifact_id=report.artifact_id,
            validation=report,
            validation_state=ArtifactValidationState.VERIFIED,
        )


class TestExperimentPlanningReportModels:
    fixtures = ExperimentPlanningFixtures()
    def test_artifact_type_appends_fifth_value_and_keeps_schema_version(self) -> None:
        assert ArtifactType.EXPERIMENT_PLANNING_REPORT.value == "experiment_planning_report"
        assert list(ArtifactType)[4] is ArtifactType.EXPERIMENT_PLANNING_REPORT
        assert SCHEMA_VERSION == "1"

    def test_valid_payload_roundtrip_and_defaults(self) -> None:
        model = ExperimentPlanningReportPayload.model_validate(self.fixtures.sample_payload())
        dumped = model.model_dump(mode="json")
        assert set(dumped) == {
            "goal",
            "model_rationale",
            "parameters",
            "quoted_metrics",
            "run_refs",
            "objective_constraints",
            "sections",
            "exploratory_notes",
        }
        assert dumped["exploratory_notes"] == ""
        minimal = ExperimentPlanningReportPayload.model_validate(
            {
                "goal": "验证目标",
                "model_rationale": "模型假设说明",
                "quoted_metrics": self.fixtures.sample_payload()["quoted_metrics"],
                "run_refs": self.fixtures.sample_payload()["run_refs"],
            }
        )
        assert minimal.parameters == {}
        assert minimal.objective_constraints == []
        assert minimal.sections == []
        assert "template_id" not in dumped
        assert "bill_of_materials" not in dumped

    @pytest.mark.parametrize("field", ["template_id", "bill_of_materials", "unexpected"])
    def test_payload_forbids_wet_lab_and_unknown_fields(self, field: str) -> None:
        raw = self.fixtures.sample_payload()
        raw[field] = "forbidden"
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(raw)

    @pytest.mark.parametrize("bad_value", [True, False, float("nan"), float("inf"), float("-inf")])
    def test_metric_value_rejects_bool_and_non_finite(self, bad_value: float) -> None:
        raw = self.fixtures.sample_payload()
        raw["quoted_metrics"][0]["value"] = bad_value
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(raw)

    @pytest.mark.parametrize("field", ["target", "tolerance"])
    @pytest.mark.parametrize("bad_value", [True, float("nan"), float("inf")])
    def test_constraint_numbers_reject_bool_and_non_finite(
        self, field: str, bad_value: float
    ) -> None:
        raw = self.fixtures.sample_payload()
        raw["objective_constraints"][0][field] = bad_value
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(raw)

    def test_tolerance_must_be_non_negative_and_parameters_finite(self) -> None:
        negative = self.fixtures.sample_payload()
        negative["objective_constraints"][0]["tolerance"] = -0.01
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(negative)
        for bad_value in (True, float("nan"), float("inf")):
            raw = self.fixtures.sample_payload()
            raw["parameters"]["temperature_k"] = bad_value
            with pytest.raises(ValidationError):
                ExperimentPlanningReportPayload.model_validate(raw)

    @pytest.mark.parametrize("value", ["  目标自由能  ", "目标自由能"])
    def test_string_fields_strip_whitespace(self, value: str) -> None:
        raw = self.fixtures.sample_payload()
        raw["goal"] = value
        model = ExperimentPlanningReportPayload.model_validate(raw)
        assert model.goal == value.strip()

    @pytest.mark.parametrize(
        "container,field",
        [
            ("root", "goal"),
            ("root", "model_rationale"),
            ("quoted_metrics", "name"),
            ("quoted_metrics", "metric_key"),
            ("quoted_metrics", "unit"),
            ("quoted_metrics", "run_id"),
            ("quoted_metrics", "tool_call_id"),
            ("run_refs", "tool_call_id"),
            ("run_refs", "run_id"),
            ("run_refs", "purpose"),
            ("objective_constraints", "name"),
            ("objective_constraints", "metric_key"),
            ("sections", "key"),
            ("sections", "title"),
            ("sections", "content"),
        ],
    )
    def test_required_strings_reject_blank(self, container: str, field: str) -> None:
        raw = self.fixtures.sample_payload()
        if container == "root":
            raw[field] = "   "
        else:
            raw[container][0][field] = "   "
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(raw)

    def test_parameters_keys_must_be_non_blank(self) -> None:
        raw = self.fixtures.sample_payload()
        raw["parameters"] = {"   ": 1.0}
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(raw)
        rules = ArtifactPayloadRules().violations("experiment_planning_report", raw)
        assert rules

    def test_quoted_metrics_and_run_refs_require_at_least_one(self) -> None:
        for field in ("quoted_metrics", "run_refs"):
            raw = self.fixtures.sample_payload()
            raw[field] = []
            with pytest.raises(ValidationError):
                ExperimentPlanningReportPayload.model_validate(raw)

    def test_submodels_forbid_extra_fields(self) -> None:
        with pytest.raises(ValidationError):
            QuotedMetric(
                **self.fixtures.sample_payload()["quoted_metrics"][0], unknown="x"
            )
        with pytest.raises(ValidationError):
            RunReference(
                **self.fixtures.sample_payload()["run_refs"][0], unknown="x"
            )
        with pytest.raises(ValidationError):
            ObjectiveConstraint(
                **self.fixtures.sample_payload()["objective_constraints"][0], unknown="x"
            )
        with pytest.raises(ValidationError):
            PlanningSection(key="k", title="t", content="c", unknown="x")


class TestPlanningToolOutputModels:
    fixtures = ExperimentPlanningFixtures()
    def test_submit_output_passed_roundtrip(self) -> None:
        payload = ExperimentPlanningReportPayload.model_validate(
            self.fixtures.sample_payload()
        ).model_dump(mode="json")
        card = self.fixtures.sample_card()
        report_id = str(card.artifact_id)
        output = SubmitExperimentPlanningReportOutput(
            ok=True,
            published=True,
            submission_id=str(uuid4()),
            report_id=report_id,
            validation=card.validation or self.fixtures.valid_report(payload),
            artifact_card=card,
            reason="核验通过并已生成待确认产物。",
        )
        restored = SubmitExperimentPlanningReportOutput.model_validate(
            json.loads(output.model_dump_json())
        )
        assert restored.published is True
        assert restored.report_id == report_id
        assert restored.artifact_card is not None
        assert restored.artifact_card.artifact_type is ArtifactType.EXPERIMENT_PLANNING_REPORT
        assert restored.artifact_card.validation is not None
        assert restored.artifact_card.validation.binds_payload(payload)

    def test_submit_output_failed_has_no_report_or_card(self) -> None:
        payload = ExperimentPlanningReportPayload.model_validate(
            self.fixtures.sample_payload()
        ).model_dump(mode="json")
        failed = self.fixtures.valid_report(payload, passed=False)
        output = SubmitExperimentPlanningReportOutput(
            ok=True,
            published=False,
            submission_id=str(uuid4()),
            report_id=None,
            validation=failed,
            artifact_card=None,
            reason="引用指标与实测结果不一致。",
        )
        assert output.report_id is None
        assert output.artifact_card is None
        assert output.validation.passed is False

    def test_output_models_forbid_extra_fields(self) -> None:
        failed = self.fixtures.valid_report(passed=False)
        with pytest.raises(ValidationError):
            SubmitExperimentPlanningReportOutput(
                ok=True,
                published=False,
                submission_id="s-1",
                report_id=None,
                validation=failed,
                artifact_card=None,
                reason="未通过",
                extra="x",
            )
        validate_output = ValidateExperimentPlanningReportOutput(
            ok=True,
            submission_id="s-2",
            validation=failed,
            reason="预检未通过",
        )
        assert validate_output.model_dump()["submission_id"] == "s-2"
        with pytest.raises(ValidationError):
            ValidateExperimentPlanningReportOutput(
                ok=True,
                submission_id="s-2",
                validation=failed,
                reason="预检未通过",
                extra="x",
            )


class TestExperimentPlanningPayloadRules:
    fixtures = ExperimentPlanningFixtures()
    def test_valid_payload_passes_shared_rules(self) -> None:
        rules = ArtifactPayloadRules()
        payload = self.fixtures.sample_payload()
        assert rules.violations("experiment_planning_report", payload) == []
        rules.validate("experiment_planning_report", payload)

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda p: p.update({"goal": " "}),
            lambda p: p.update({"template_id": "wet_lab"}),
            lambda p: p["quoted_metrics"][0].update({"value": float("nan")}),
            lambda p: p["quoted_metrics"][0].update({"value": True}),
            lambda p: p.update({"quoted_metrics": []}),
            lambda p: p.update({"run_refs": []}),
        ],
    )
    def test_schema_violations_return_chinese_messages(self, mutate) -> None:
        payload = copy.deepcopy(self.fixtures.sample_payload())
        mutate(payload)
        violations = ArtifactPayloadRules().violations("experiment_planning_report", payload)
        assert violations
        assert all(item.artifact_type == "experiment_planning_report" for item in violations)
        assert all(self.has_chinese(item.message) for item in violations)
        with pytest.raises(ArtifactPayloadError) as captured:
            ArtifactPayloadRules().validate("experiment_planning_report", payload)
        assert self.has_chinese(str(captured.value))

    def test_duplicate_run_refs_rejected_with_chinese_message(self) -> None:
        payload = self.fixtures.sample_payload()
        payload["run_refs"].append(dict(payload["run_refs"][0]))
        violations = ArtifactPayloadRules().violations("experiment_planning_report", payload)
        assert violations
        assert any("重复" in item.message for item in violations)
        assert all(self.has_chinese(item.message) for item in violations)

    def test_quoted_metric_source_must_be_declared_in_run_refs(self) -> None:
        payload = self.fixtures.sample_payload()
        payload["quoted_metrics"][0]["run_id"] = "run-unlisted"
        violations = ArtifactPayloadRules().violations("experiment_planning_report", payload)
        assert violations
        assert any("run_refs" in item.path or "引用" in item.message for item in violations)
        assert all(self.has_chinese(item.message) for item in violations)

    def test_objective_constraint_and_parameters_invariants_enforced(self) -> None:
        payload = self.fixtures.sample_payload()
        payload["parameters"][" "] = 1.0
        violations = ArtifactPayloadRules().violations("experiment_planning_report", payload)
        assert violations and all(self.has_chinese(item.message) for item in violations)

    def test_non_dict_payload_rejected(self) -> None:
        assert ArtifactPayloadRules().violations("experiment_planning_report", [1]) != []

    def test_failed_validation_report_cannot_bind_artifact_identity(self) -> None:
        failed = self.fixtures.valid_report(passed=False)
        bound = failed.bind_artifact(str(uuid4()), failed.input)
        with pytest.raises(ValidationError):
            ValidationReport.model_validate(bound.model_dump())
        with pytest.raises(ValidationError):
            ValidationReport.model_validate(
                {**failed.model_dump(), "artifact_id": str(uuid4())}
            )

    def test_schema_snapshots_include_new_type_and_payload_schema(self) -> None:
        exported = SchemaExporter.export()
        assert "experiment_planning_payload.schema.json" in exported
        snapshot = json.loads(
            (SCHEMA_DIR / "experiment_planning_payload.schema.json").read_text()
        )
        assert exported["experiment_planning_payload.schema.json"] == snapshot
        card_snapshot = json.loads((SCHEMA_DIR / "artifact_card.schema.json").read_text())
        assert exported["artifact_card.schema.json"] == card_snapshot
        serialized = json.dumps(card_snapshot)
        assert "experiment_planning_report" in serialized

    @staticmethod
    def has_chinese(text: str) -> bool:
        return any("一" <= char <= "鿿" for char in text)

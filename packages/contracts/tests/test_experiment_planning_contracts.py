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
    SchemaExporter,
    SubmitExperimentPlanningReportOutput,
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

    def sample_card(self) -> ArtifactCard:
        payload = ExperimentPlanningReportPayload.model_validate(
            self.sample_payload()
        ).model_dump(mode="json")
        return ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
            title="实验规划报告",
            summary="正式求解支撑的实验规划",
            payload=payload,
            refs=[],
            revision=1,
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
            }
        )
        assert minimal.parameters == {}
        assert minimal.objective_constraints == []
        assert minimal.sections == []
        assert "template_id" not in dumped
        assert "bill_of_materials" not in dumped

    def test_removed_run_reference_fields_are_forbidden(self) -> None:
        raw = self.fixtures.sample_payload()
        raw["run_refs"] = [
            {"tool_call_id": "tc-1", "run_id": "run-1", "purpose": "正式求解"}
        ]
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(raw)
        for field in ("run_id", "tool_call_id"):
            metric = self.fixtures.sample_payload()
            metric["quoted_metrics"][0][field] = "x"
            with pytest.raises(ValidationError):
                ExperimentPlanningReportPayload.model_validate(metric)
            violations = ArtifactPayloadRules().violations("experiment_planning_report", metric)
            assert any(field in item.path for item in violations)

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

    def test_quoted_metrics_require_at_least_one(self) -> None:
        raw = self.fixtures.sample_payload()
        raw["quoted_metrics"] = []
        with pytest.raises(ValidationError):
            ExperimentPlanningReportPayload.model_validate(raw)

    def test_submodels_forbid_extra_fields(self) -> None:
        with pytest.raises(ValidationError):
            QuotedMetric(
                **self.fixtures.sample_payload()["quoted_metrics"][0], unknown="x"
            )
        with pytest.raises(ValidationError):
            ObjectiveConstraint(
                **self.fixtures.sample_payload()["objective_constraints"][0], unknown="x"
            )
        with pytest.raises(ValidationError):
            PlanningSection(key="k", title="t", content="c", unknown="x")


class TestPlanningToolOutputModels:
    fixtures = ExperimentPlanningFixtures()
    def test_submit_output_roundtrip_with_plain_artifact_card(self) -> None:
        card = self.fixtures.sample_card()
        report_id = str(uuid4())
        output = SubmitExperimentPlanningReportOutput(
            ok=True,
            published=True,
            submission_id=str(uuid4()),
            report_id=report_id,
            artifact_card=card,
            reason="预检通过并已发布实验规划报告产物卡片。",
        )
        restored = SubmitExperimentPlanningReportOutput.model_validate(
            json.loads(output.model_dump_json())
        )
        assert restored.published is True
        assert restored.report_id == report_id
        assert restored.artifact_card is not None
        assert restored.artifact_card.artifact_type is ArtifactType.EXPERIMENT_PLANNING_REPORT
        assert restored.artifact_card.validation is None
        assert restored.artifact_card.validation_state is ArtifactValidationState.UNVERIFIED
        assert "validation" not in output.model_dump(mode="json")

    def test_output_model_forbids_extra_fields(self) -> None:
        card = self.fixtures.sample_card()
        with pytest.raises(ValidationError):
            SubmitExperimentPlanningReportOutput(
                ok=True,
                published=True,
                submission_id="s-1",
                report_id=str(uuid4()),
                artifact_card=card,
                reason="预检通过",
                extra="x",
            )

    def test_generic_validation_contract_remains_available(self) -> None:
        payload = self.fixtures.sample_payload()
        report = ValidationReport(
            validation_id=str(uuid4()),
            domain="molecule_candidates",
            status=ValidationStatus.PASSED,
            scope=ValidationScope(
                domain="候选分子",
                covered=["规则校验"],
                limitations=["仅覆盖已编码规则"],
                required_inputs=["候选分子载荷"],
            ),
            input=payload,
            input_hash=ValidationReport.canonical_hash(payload),
            rule_set_version="rules-v1",
            implementation_version="impl-v1",
        )
        assert report.passed is True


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

    def test_objective_constraint_and_parameters_invariants_enforced(self) -> None:
        payload = self.fixtures.sample_payload()
        payload["parameters"][" "] = 1.0
        violations = ArtifactPayloadRules().violations("experiment_planning_report", payload)
        assert violations and all(self.has_chinese(item.message) for item in violations)

    def test_non_dict_payload_rejected(self) -> None:
        assert ArtifactPayloadRules().violations("experiment_planning_report", [1]) != []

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

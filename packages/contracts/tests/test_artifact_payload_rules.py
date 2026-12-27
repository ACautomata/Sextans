from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    ArtifactPayloadError,
    ArtifactPayloadRules,
    BillOfMaterialsItem,
    ExperimentStep,
    FormulationCandidateRecord,
    FormulationCandidatesPayload,
    FormulationComponentInput,
    FormulationValidationReport,
    RankCriteria,
    RankedCandidate,
)

EXPECTED_MESSAGES = {
    "steps[0].order": "order must be >= 1",
    "steps[0].duration_min": "duration_min must be >= 0",
    "bill_of_materials[0].ratio": "ratio must be <= 1",
    "bill_of_materials[0].amount": "amount must be >= 0",
}

EXPERIMENT_PLAN_PAYLOAD = {
    "template_id": "electrolyte_preparation",
    "template_name": "电解液配制实验方案",
    "template_version": 2,
    "title": "实验方案：高镍三元电解液候选配方 A",
    "objective": "验证成膜性能",
    "sections": [{"title": "实验目的", "content": "验证成膜性能"}],
    "steps": [
        {
            "order": 1,
            "title": "原料准备与称量",
            "description": "按物料清单称量各组分。",
            "duration_min": 30,
        }
    ],
    "bill_of_materials": [
        {"name": "碳酸乙烯酯", "role": "溶剂", "ratio": 0.3, "amount": 30.0, "unit": "g"}
    ],
    "params": {},
    "evidence_refs": [],
}


class TestArtifactPayloadRules:
    @staticmethod
    def experiment_plan_payload() -> dict:
        return copy.deepcopy(EXPERIMENT_PLAN_PAYLOAD)

    def test_experiment_plan_payload_accepts_range_boundaries(self) -> None:
        payload = self.experiment_plan_payload()
        payload["steps"][0]["order"] = 1
        payload["steps"][0]["duration_min"] = 0
        payload["bill_of_materials"][0]["ratio"] = 1.0
        payload["bill_of_materials"][0]["amount"] = 0
        ArtifactPayloadRules().validate("experiment_plan", payload)

    def test_experiment_plan_payload_reports_structured_range_violations(self) -> None:
        payload = self.experiment_plan_payload()
        payload["steps"][0]["order"] = 0
        payload["steps"][0]["duration_min"] = -5
        payload["bill_of_materials"][0]["ratio"] = 1.2
        payload["bill_of_materials"][0]["amount"] = -1
        with pytest.raises(ArtifactPayloadError) as captured:
            ArtifactPayloadRules().validate("experiment_plan", payload)
        error = captured.value
        assert [(violation.path, violation.message) for violation in error.violations] == [
            ("steps[0].order", EXPECTED_MESSAGES["steps[0].order"]),
            ("steps[0].duration_min", EXPECTED_MESSAGES["steps[0].duration_min"]),
            ("bill_of_materials[0].ratio", EXPECTED_MESSAGES["bill_of_materials[0].ratio"]),
            ("bill_of_materials[0].amount", EXPECTED_MESSAGES["bill_of_materials[0].amount"]),
        ]
        assert error.artifact_type == "experiment_plan"
        assert error.details()["artifact_type"] == "experiment_plan"
        assert [item["path"] for item in error.details()["violations"]] == [
            "steps[0].order",
            "steps[0].duration_min",
            "bill_of_materials[0].ratio",
            "bill_of_materials[0].amount",
        ]

    def test_contract_models_use_the_same_numeric_ranges(self) -> None:
        with pytest.raises(ValidationError):
            BillOfMaterialsItem(name="x", ratio=1.2)
        with pytest.raises(ValidationError):
            BillOfMaterialsItem(name="x", ratio=-0.1)
        with pytest.raises(ValidationError):
            BillOfMaterialsItem(name="x", amount=-1)
        BillOfMaterialsItem(name="x", ratio=1.0, amount=0)
        with pytest.raises(ValidationError):
            ExperimentStep(order=0, title="t", description="d")
        with pytest.raises(ValidationError):
            ExperimentStep(order=1, title="t", description="d", duration_min=-1)
        with pytest.raises(ValidationError):
            FormulationComponentInput(name="x", ratio=1.2)
        with pytest.raises(ValidationError):
            FormulationCandidatesPayload(
                candidates=[
                    FormulationCandidateRecord(
                        name="x",
                        components=[{"name": "x", "ratio": 1.2}],
                        validation_report=FormulationValidationReport(passed=True),
                    )
                ]
            )
        with pytest.raises(ValidationError):
            RankedCandidate(
                rank=0, molecule_id="m", properties={}, score=1.0, rationale="r"
            )
        with pytest.raises(ValidationError):
            RankCriteria(weights={"homo_ev": 1.0}, top_k=101)
        with pytest.raises(ValidationError):
            RankCriteria(weights={"homo_ev": 1.0}, top_k=0)

    def test_formulation_candidates_payload_reports_ratio_violations(self) -> None:
        payload = {
            "candidates": [
                {
                    "name": "候选配方",
                    "components": [
                        {"name": "碳酸乙烯酯", "ratio": 0.3},
                        {"name": "六氟磷酸锂", "ratio": 1.5},
                    ],
                }
            ]
        }
        violations = ArtifactPayloadRules().violations("formulation_candidates", payload)
        assert [(item.path, item.message) for item in violations] == [
            ("candidates[0].components[1].ratio", "ratio must be <= 1")
        ]

    def test_molecule_candidates_payload_reports_numeric_violations(self) -> None:
        payload = {
            "candidates": [
                {
                    "molecule_id": "M-1",
                    "rank": 0,
                    "score": float("inf"),
                    "properties": {"homo_ev": -6.8, "logp": float("nan")},
                }
            ],
            "excluded": [],
            "criteria": {
                "weights": {"homo_ev": 1.0, "logp": float("inf")},
                "ranges": {"homo_ev": {"min": -8.0, "max": float("nan")}},
                "top_k": 101,
            },
        }
        violations = ArtifactPayloadRules().violations("molecule_candidates", payload)
        assert [(item.path, item.rule) for item in violations] == [
            ("candidates[0].rank", "minimum"),
            ("candidates[0].score", "number"),
            ("candidates[0].properties.logp", "number"),
            ("criteria.weights.logp", "number"),
            ("criteria.top_k", "maximum"),
            ("criteria.ranges.homo_ev.max", "number"),
        ]

    def test_molecule_candidates_payload_accepts_valid_published_shape(self) -> None:
        payload = {
            "candidates": [
                {
                    "molecule_id": "M-1",
                    "name": "碳酸乙烯酯",
                    "smiles": "C1COC(=O)O1",
                    "properties": {"homo_ev": -7.1, "logp": -0.3},
                    "property_sources": {"homo_ev": {"source": "computed"}},
                    "rank": 1,
                    "score": -0.5,
                    "rationale": "HOMO 能级更低",
                }
            ],
            "excluded": [],
            "criteria": {
                "weights": {"homo_ev": -1.0},
                "ranges": {"homo_ev": {"min": -10.0, "max": 0.0}},
                "top_k": 10,
            },
        }
        ArtifactPayloadRules().validate("molecule_candidates", payload)
        ArtifactPayloadRules().validate("evidence_list", {"items": []})

    def test_structural_violations_keep_existing_rejection_messages(self) -> None:
        violations = ArtifactPayloadRules().violations(
            "experiment_plan",
            {
                "steps": [{"order": 1, "title": " ", "description": None}],
                "bill_of_materials": {"bad": True},
            },
        )
        assert [item.message for item in violations] == [
            "steps.title is required",
            "steps.description must be a string",
            "bill_of_materials must be a list",
        ]
        with pytest.raises(ArtifactPayloadError, match="steps must be a list"):
            ArtifactPayloadRules.records_of("bad", "steps")
        with pytest.raises(ArtifactPayloadError, match="steps entries must be objects"):
            ArtifactPayloadRules.records_of([{"title": "ok"}, "bad"], "steps")

    def test_component_ratio_violations_reuse_shared_ratio_bounds(self) -> None:
        violations = ArtifactPayloadRules().component_ratio_violations(
            [
                {"name": "碳酸乙烯酯", "ratio": 0.3},
                {"name": "六氟磷酸锂", "ratio": -0.1},
                {"name": "溶剂", "ratio": "half"},
            ],
            artifact_type="formulation_candidates",
        )
        assert [(item.path, item.message) for item in violations] == [
            ("components[1].ratio", "ratio must be >= 0"),
            ("components[2].ratio", "ratio must be a number"),
        ]

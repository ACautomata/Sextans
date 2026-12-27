from __future__ import annotations

import copy
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from application.artifact.model import Artifact, ArtifactPayloadRules, InvalidArtifactInput

PLAN_PAYLOAD = {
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


class TestArtifactPayloadContract:
    def artifact(self, artifact_type: str, payload: dict) -> Artifact:
        return Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type=artifact_type,
            title="候选产物",
            summary="摘要",
            payload=copy.deepcopy(payload),
            now=datetime.now(UTC),
        )

    def test_control_plane_rules_reject_molecule_candidates_out_of_shared_ranges(self) -> None:
        payload = {
            "candidates": [
                {
                    "molecule_id": "M-1",
                    "rank": 0,
                    "score": 0.5,
                    "properties": {"homo_ev": -7.1},
                }
            ],
            "criteria": {"weights": {"homo_ev": -1.0}, "top_k": 10},
        }
        artifact = self.artifact("molecule_candidates", payload)
        with pytest.raises(InvalidArtifactInput, match="rank must be >= 1"):
            artifact.decide("confirm", None, datetime.now(UTC))
        with pytest.raises(InvalidArtifactInput, match="rank must be >= 1"):
            ArtifactPayloadRules().validate("molecule_candidates", payload)

    def test_control_plane_rules_keep_shared_experiment_plan_messages(self) -> None:
        payload = copy.deepcopy(PLAN_PAYLOAD)
        payload["steps"][0]["duration_min"] = -5
        payload["bill_of_materials"][0]["ratio"] = 1.2
        violations = []
        with pytest.raises(InvalidArtifactInput) as captured:
            ArtifactPayloadRules().validate("experiment_plan", payload)
        assert str(captured.value) == "duration_min must be >= 0"
        violations.append(str(captured.value))
        payload["steps"][0]["duration_min"] = 30
        with pytest.raises(InvalidArtifactInput) as captured_ratio:
            ArtifactPayloadRules().validate("experiment_plan", payload)
        assert str(captured_ratio.value) == "ratio must be <= 1"
        assert violations == ["duration_min must be >= 0"]

    def test_control_plane_rules_accept_legal_experiment_plan(self) -> None:
        artifact = self.artifact("experiment_plan", PLAN_PAYLOAD)
        confirmed = artifact.decide("confirm", None, datetime.now(UTC))
        assert confirmed.status == "approved"

    def test_control_plane_structural_helpers_report_invalid_input(self) -> None:
        with pytest.raises(InvalidArtifactInput, match="steps must be a list"):
            ArtifactPayloadRules.records_of("bad", "steps")
        assert ArtifactPayloadRules.object_items(["bad", {"title": "ok"}]) == [{"title": "ok"}]

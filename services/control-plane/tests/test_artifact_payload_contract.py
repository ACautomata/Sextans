from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from application.artifact.model import Artifact, ArtifactPayloadRules, InvalidArtifactInput
from formulation.application.formulation.model import (
    FormulationRule,
    InvalidFormulationQuery,
    ValidateFormulationRequest,
)
from formulation.application.formulation.publication import FormulationPublication
from properties.application.properties.publication import InMemoryPublicationRepository
from properties.application.properties.use_case import RankCandidates
from sextans.contracts import (
    ArtifactPayloadError,
    RankCandidate,
    RankCriteria,
    RuleSeverity,
)
from sextans.contracts import ArtifactPayloadRules as SharedArtifactPayloadRules
from templates.application.template.seed import TemplateSeedLoader

SEED_DIR = (
    Path(__file__).resolve().parents[3]
    / "services"
    / "mcp"
    / "experiment-templates"
    / "src"
    / "templates"
    / "seed"
    / "templates"
)
FORMULATION_COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
]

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
        assert SharedArtifactPayloadRules.object_items(["bad", {"title": "ok"}]) == [
            {"title": "ok"}
        ]

    def test_mcp_produced_payloads_pass_control_plane_confirmation(self) -> None:
        tenant_id = uuid4()
        templates = TemplateSeedLoader.load(SEED_DIR, tenant_id)
        template = next(
            item
            for item in templates
            if item.name == "electrolyte_preparation" and item.version == 2
        )
        plan_payload = template.render(
            {
                "formulation_name": "高镍三元电解液候选配方 A",
                "components": FORMULATION_COMPONENTS,
                "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                "batch_size_g": 100,
                "evidence_refs": ["P-1"],
            }
        )
        plan_card = template.to_artifact_card(plan_payload)

        request = ValidateFormulationRequest.from_request(
            components=FORMULATION_COMPONENTS,
            process_params={"temperature_c": 45, "water_content_ppm": 12},
            name="高镍三元电解液候选配方 A",
        )
        rule = FormulationRule(
            id=uuid4(),
            tenant_id=tenant_id,
            rule_key="ratio.sum",
            description="配方各组分配比之和应为 1",
            expression={"type": "ratio_sum", "min": 0.99, "max": 1.01},
            severity=RuleSeverity.ERROR,
            active=True,
        )
        formulation_card = (
            FormulationPublication()
            .evaluate(tenant_id, "parity-formulation", request, [rule])
            .card
        )
        assert formulation_card is not None

        molecule_card = (
            asyncio.run(
                RankCandidates().publish(
                    InMemoryPublicationRepository(),
                    tenant_id,
                    "parity-molecule",
                    [
                        RankCandidate(
                            molecule_id="M-1",
                            name="碳酸乙烯酯",
                            smiles="C1COC(=O)O1",
                            properties={"homo_ev": -7.1, "logp": -0.3},
                        )
                    ],
                    RankCriteria(weights={"homo_ev": -1.0, "logp": -0.5}, top_k=5),
                )
            ).artifact_card
        )
        assert molecule_card is not None

        for artifact_type, card in (
            ("experiment_plan", plan_card),
            ("formulation_candidates", formulation_card),
            ("molecule_candidates", molecule_card),
        ):
            artifact = self.artifact(artifact_type, card.payload)
            confirmed = artifact.decide("confirm", None, datetime.now(UTC))
            assert confirmed.status == "approved"

    def test_mcp_and_control_plane_share_out_of_range_rejection_messages(self) -> None:
        tenant_id = uuid4()
        templates = TemplateSeedLoader.load(SEED_DIR, tenant_id)
        template = next(
            item
            for item in templates
            if item.name == "electrolyte_preparation" and item.version == 2
        )
        with pytest.raises(ArtifactPayloadError) as mcp_plan_error:
            template.render(
                {
                    "formulation_name": "A",
                    "components": [{"name": "碳酸乙烯酯", "ratio": 1.5}],
                    "batch_size_g": 100,
                }
            )
        invalid_plan = copy.deepcopy(PLAN_PAYLOAD)
        invalid_plan["bill_of_materials"][0]["ratio"] = 1.5
        with pytest.raises(InvalidArtifactInput) as control_plan_error:
            ArtifactPayloadRules().validate("experiment_plan", invalid_plan)
        assert str(mcp_plan_error.value) == str(control_plan_error.value) == "ratio must be <= 1"
        assert mcp_plan_error.value.violations[0].rule == "maximum"

        invalid_components = [
            {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 1.5},
        ]
        with pytest.raises(InvalidFormulationQuery) as mcp_formulation_error:
            ValidateFormulationRequest.from_request(invalid_components)
        with pytest.raises(InvalidArtifactInput) as control_formulation_error:
            ArtifactPayloadRules().validate(
                "formulation_candidates",
                {"candidates": [{"components": invalid_components}]},
            )
        assert (
            str(mcp_formulation_error.value)
            == str(control_formulation_error.value)
            == "ratio must be <= 1"
        )
        assert mcp_formulation_error.value.details["violations"][0]["path"] == "components[0].ratio"

        invalid_molecule = {
            "candidates": [{"molecule_id": "M-1", "rank": 1, "score": 0.5}],
            "criteria": {"weights": {"homo_ev": -1.0}, "top_k": 101},
        }
        with pytest.raises(InvalidArtifactInput) as control_molecule_error:
            ArtifactPayloadRules().validate("molecule_candidates", invalid_molecule)
        shared_violations = SharedArtifactPayloadRules().rank_criteria_violations(
            invalid_molecule["criteria"], artifact_type="molecule_candidates"
        )
        assert str(control_molecule_error.value) == shared_violations[0].message
        assert str(control_molecule_error.value) == "top_k must be <= 100"

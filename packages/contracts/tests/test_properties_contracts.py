from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    ArtifactCard,
    ArtifactType,
    ComputePropertiesInput,
    ComputePropertiesOutput,
    MoleculeProperties,
    RankCandidate,
    RankCandidatesInput,
    RankCandidatesOutput,
    RankCriteria,
    SchemaExporter,
    ValidationReport,
    ValidationScope,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestPropertiesContracts:
    def test_compute_properties_input_validates_bounds(self) -> None:
        parsed = ComputePropertiesInput(
            smiles=["CCO", "c1ccccc1"],
            properties=["molecular_weight", "homo_ev", "lumo_ev", "logp"],
        )
        assert parsed.smiles == ["CCO", "c1ccccc1"]
        with pytest.raises(ValidationError):
            ComputePropertiesInput(smiles=[], properties=["logp"])
        with pytest.raises(ValidationError):
            ComputePropertiesInput(smiles=["CCO"], properties=[])
        with pytest.raises(ValidationError):
            ComputePropertiesInput(smiles=["CCO"], properties=["logp"], extra="x")

    def test_compute_properties_output_reports_valid_and_invalid_molecules(self) -> None:
        output = ComputePropertiesOutput(
            results=[
                MoleculeProperties(
                    smiles="CCO",
                    valid=True,
                    molecular_formula="C2H6O",
                    molecular_weight=46.07,
                    properties={"logp": -0.28},
                ),
                MoleculeProperties(smiles="not-a-smiles", valid=False, error="无法解析的分子结构"),
            ],
            valid_count=1,
            invalid_count=1,
            summary="共计算 2 个分子，成功 1 个，无效 1 个",
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["schema_version"] == SCHEMA_VERSION
        assert dumped["results"][0]["properties"]["logp"] == -0.28
        assert dumped["results"][1]["valid"] is False

    def test_rank_candidates_input_and_output_contracts(self) -> None:
        request = RankCandidatesInput(
            candidates=[
                RankCandidate(
                    molecule_id="M-001",
                    name="1,3-丙烷磺酸内酯",
                    smiles="O=S1(=O)CCCO1",
                    properties={"homo_ev": -6.8, "logp": -0.2},
                )
            ],
            criteria=RankCriteria(weights={"homo_ev": -1.0, "logp": -0.5}, top_k=5),
        )
        assert request.criteria.weights["homo_ev"] == -1.0
        with pytest.raises(ValidationError):
            RankCriteria(weights={})
        with pytest.raises(ValidationError):
            RankCriteria(weights={"homo_ev": 1.0}, top_k=0)

        validation = ValidationReport(
            validation_id="0190f000-0000-7000-8000-0000000000e1",
            domain="molecule_candidates",
            status="indeterminate",
            scope=ValidationScope(domain="分子筛选"),
            input=request.model_dump(mode="json"),
            input_hash="sha256:" + "a" * 64,
            rule_set_version="molecule-ranking.v1",
            implementation_version="properties-v1",
        )
        output = RankCandidatesOutput(
            ranked=[],
            excluded=[],
            criteria=request.criteria,
            validation=validation,
            summary="没有满足条件的候选分子",
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["ranked"] == []
        assert dumped["artifact_card"] is None

    def test_rank_candidates_output_carries_molecule_candidates_artifact_card(self) -> None:
        card = ArtifactCard(
            artifact_type=ArtifactType.MOLECULE_CANDIDATES,
            title="候选分子（1 个）",
            summary="按 HOMO 能级排序",
            payload={"candidates": [{"molecule_id": "M-001", "rank": 1}]},
        )
        output = RankCandidatesOutput(
            ranked=[],
            excluded=[],
            criteria=RankCriteria(weights={"homo_ev": -1.0}),
            artifact_card=card,
            validation=ValidationReport(
                validation_id="0190f000-0000-7000-8000-0000000000e2",
                domain="molecule_candidates", status="passed",
                scope=ValidationScope(domain="分子筛选", covered=["homo_ev"]),
                input={"candidates": [{"molecule_id": "M-001"}]},
                input_hash="sha256:" + "b" * 64,
                rule_set_version="molecule-ranking.v1", implementation_version="properties-v1",
            ),
            summary="已排序 1 个候选分子",
        )
        assert output.artifact_card is not None
        assert output.artifact_card.artifact_type == ArtifactType.MOLECULE_CANDIDATES

    def test_properties_json_schema_snapshots_match(self) -> None:
        exported = SchemaExporter.export()
        for filename in (
            "compute_properties_input.schema.json",
            "compute_properties_output.schema.json",
            "rank_candidates_input.schema.json",
            "rank_candidates_output.schema.json",
        ):
            assert filename in exported, f"{filename} missing from SchemaExporter"
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot, f"{filename} drifted; run `make schemas`"

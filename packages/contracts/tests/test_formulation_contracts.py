from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    ArtifactCard,
    ArtifactType,
    FindSimilarFormulationsInput,
    FindSimilarFormulationsOutput,
    FormulationCandidateRecord,
    FormulationCandidatesPayload,
    FormulationComponentInput,
    FormulationSpecQuery,
    FormulationValidationReport,
    RuleSeverity,
    SchemaExporter,
    SimilarFormulationRecord,
    ValidateFormulationInput,
    ValidateFormulationOutput,
    ValidationFinding,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestFormulationContracts:
    def test_formulation_component_and_validate_input_validation(self) -> None:
        parsed = ValidateFormulationInput(
            components=[
                FormulationComponentInput(name="碳酸乙烯酯", role="solvent", ratio=0.3),
                FormulationComponentInput(name="六氟磷酸锂", role="lithium_salt", ratio=0.2),
            ],
            process_params={"water_content_ppm": 12},
            name="高镍三元电解液候选配方 A",
        )
        assert parsed.components[0].ratio == 0.3
        assert parsed.process_params["water_content_ppm"] == 12
        with pytest.raises(ValidationError):
            ValidateFormulationInput(components=[])
        with pytest.raises(ValidationError):
            FormulationComponentInput(name="", role="solvent", ratio=0.3)
        with pytest.raises(ValidationError):
            FormulationComponentInput(name="碳酸乙烯酯", role="solvent", ratio=1.5)
        with pytest.raises(ValidationError):
            FormulationComponentInput(name="碳酸乙烯酯", role="solvent", ratio=-0.1)
        with pytest.raises(ValidationError):
            ValidateFormulationInput(
                components=[FormulationComponentInput(name="碳酸乙烯酯", ratio=1.0)],
                extra_field="x",
            )

    def test_validate_output_carries_report_and_formulation_candidates_card(self) -> None:
        finding = ValidationFinding(
            rule_key="ratio.sum",
            description="配比之和应为 1",
            category="ratio",
            severity=RuleSeverity.ERROR,
            passed=True,
            message="配比之和为 1.00，符合要求",
        )
        report = FormulationValidationReport(
            passed=True,
            rules_checked=1,
            errors=0,
            warnings=0,
            findings=[finding],
        )
        candidate = FormulationCandidateRecord(
            name="高镍三元电解液候选配方 A",
            components=[FormulationComponentInput(name="碳酸乙烯酯", role="solvent", ratio=1.0)],
            process_params={"water_content_ppm": 12},
            validation_report=report,
        )
        card = ArtifactCard(
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            title="候选配方：高镍三元电解液候选配方 A",
            summary="通过 1 条规则校验",
            payload=FormulationCandidatesPayload(candidates=[candidate]).model_dump(mode="json"),
        )
        output = ValidateFormulationOutput(
            passed=True,
            report=report,
            artifact_card=card,
            summary="通过 1 条规则校验",
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["schema_version"] == SCHEMA_VERSION
        assert dumped["ok"] is True
        assert dumped["artifact_card"]["artifact_type"] == "formulation_candidates"
        payload = FormulationCandidatesPayload.model_validate(dumped["artifact_card"]["payload"])
        assert payload.candidates[0].validation_report.findings[0].rule_key == "ratio.sum"
        assert payload.candidates[0].process_params == {"water_content_ppm": 12}

        failed = ValidateFormulationOutput(passed=False, report=report, summary="未通过")
        assert failed.artifact_card is None

    def test_find_similar_formulations_contracts(self) -> None:
        request = FindSimilarFormulationsInput(
            spec=FormulationSpecQuery(
                components=[
                    FormulationComponentInput(name="碳酸乙烯酯", role="solvent", ratio=0.3)
                ],
                process_params={"temperature_c": 45},
            )
        )
        assert request.spec.components[0].name == "碳酸乙烯酯"
        with pytest.raises(ValidationError):
            FindSimilarFormulationsInput(spec={"components": [], "process_params": {}})
        with pytest.raises(ValidationError):
            FindSimilarFormulationsInput(spec={"components": [], "process_params": {}, "bogus": 1})

        output = FindSimilarFormulationsOutput(
            spec=request.spec,
            items=[
                SimilarFormulationRecord(
                    formulation_id="0190f000-0000-7000-9000-000000000001",
                    name="高镍三元电解液基准配方",
                    components=request.spec.components,
                    process_params={"temperature_c": 45},
                    source="seed",
                    similarity=0.9,
                    match_reason="共享 1 个组分",
                )
            ],
            total=1,
            summary="找到 1 个相似配方",
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["items"][0]["similarity"] == 0.9

        empty = FindSimilarFormulationsOutput(spec=request.spec, summary="未找到相似的历史配方")
        assert empty.ok is True
        assert empty.items == []

    def test_formulation_json_schema_snapshots_match(self) -> None:
        exported = SchemaExporter.export()
        for filename in (
            "validate_formulation_input.schema.json",
            "validate_formulation_output.schema.json",
            "find_similar_formulations_input.schema.json",
            "find_similar_formulations_output.schema.json",
            "formulation_candidates_payload.schema.json",
        ):
            assert filename in exported, f"{filename} missing from SchemaExporter"
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot, f"{filename} drifted; run `make schemas`"

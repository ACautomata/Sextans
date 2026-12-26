from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    ArtifactCard,
    ArtifactType,
    BillOfMaterialsItem,
    ExperimentPlanPayload,
    ExperimentPlanSection,
    ExperimentStep,
    ListTemplatesOutput,
    RenderExperimentPlanInput,
    RenderExperimentPlanOutput,
    SchemaExporter,
    TemplateParameter,
    TemplateSummary,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestTemplateContracts:
    def test_list_templates_output_is_ok_when_empty(self) -> None:
        empty = ListTemplatesOutput(summary="暂无可用实验模板")
        dumped = json.loads(empty.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["items"] == []
        assert dumped["total"] == 0
        assert dumped["schema_version"] == SCHEMA_VERSION

        listed = ListTemplatesOutput(
            items=[
                TemplateSummary(
                    template_id="electrolyte_preparation",
                    name="电解液配制实验方案",
                    description="锂离子电池电解液配制",
                    version=2,
                    parameters=[
                        TemplateParameter(
                            name="formulation_name",
                            label="配方名称",
                            type="string",
                            required=True,
                        ),
                        TemplateParameter(
                            name="batch_size_g",
                            label="配制批次质量（g）",
                            type="number",
                            default=100,
                        ),
                    ],
                )
            ],
            total=1,
            summary="共 1 个可用实验模板",
        )
        assert listed.items[0].version == 2
        assert listed.items[0].parameters[1].default == 100

    def test_render_experiment_plan_contracts(self) -> None:
        request = RenderExperimentPlanInput(
            template_id="electrolyte_preparation",
            params={"formulation_name": "高镍三元电解液候选配方 A"},
        )
        assert request.template_id == "electrolyte_preparation"
        with pytest.raises(ValidationError):
            RenderExperimentPlanInput(template_id="", params={})
        with pytest.raises(ValidationError):
            RenderExperimentPlanInput(template_id="x", params={}, bogus=1)

        payload = ExperimentPlanPayload(
            template_id="electrolyte_preparation",
            template_name="电解液配制实验方案",
            template_version=2,
            title="实验方案：高镍三元电解液候选配方 A",
            objective="验证成膜性能",
            sections=[ExperimentPlanSection(title="实验目的", content="验证成膜性能")],
            steps=[
                ExperimentStep(
                    order=1,
                    title="原料准备与称量",
                    description="按物料清单称量各组分",
                    duration_min=30,
                )
            ],
            bill_of_materials=[
                BillOfMaterialsItem(
                    name="碳酸乙烯酯",
                    role="溶剂",
                    ratio=0.3,
                    amount=30.0,
                    unit="g",
                )
            ],
            params={"formulation_name": "高镍三元电解液候选配方 A"},
            evidence_refs=["P-1"],
        )
        card = ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLAN,
            title=payload.title,
            summary="电解液配制实验方案（v2），含 1 个章节、1 个步骤、1 项物料",
            payload=payload.model_dump(mode="json"),
        )
        output = RenderExperimentPlanOutput(
            template_id="electrolyte_preparation",
            template_name="电解液配制实验方案",
            template_version=2,
            artifact_card=card,
            summary=card.summary,
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["artifact_card"]["artifact_type"] == "experiment_plan"
        restored = ExperimentPlanPayload.model_validate(dumped["artifact_card"]["payload"])
        assert restored.bill_of_materials[0].amount == 30.0
        assert restored.steps[0].duration_min == 30

    def test_template_json_schema_snapshots_match(self) -> None:
        exported = SchemaExporter.export()
        for filename in (
            "list_templates_output.schema.json",
            "render_experiment_plan_input.schema.json",
            "render_experiment_plan_output.schema.json",
            "experiment_plan_payload.schema.json",
        ):
            assert filename in exported, f"{filename} missing from SchemaExporter"
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot, f"{filename} drifted; run `make schemas`"

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from templates.application.template.model import (
    ExperimentTemplate,
    InvalidTemplateBody,
    InvalidTemplateQuery,
    RenderRequest,
    TemplateBody,
    TemplateNotFound,
    TemplateRef,
)
from templates.application.template.seed import (
    InvalidSeedData,
    TemplateSeedLoader,
)

SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "templates" / "seed" / "templates"
TENANT = UUID("0190f000-0000-7000-8000-0000000000c1")

FORMULATION_PARAMS = {
    "formulation_name": "高镍三元电解液候选配方 A",
    "components": [
        {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
        {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
        {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
        {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
    ],
    "process_params": {"temperature_c": 45, "water_content_ppm": 12, "mixing_time_min": 30},
    "batch_size_g": 100,
    "evidence_refs": ["P-1"],
}


class TestTemplateDomain:
    """Experiment template domain and rendering behavior."""

    def load_template(self, name: str, version: int) -> ExperimentTemplate:
        templates = TemplateSeedLoader.load(SEED_DIR, TENANT)
        return next(t for t in templates if t.name == name and t.version == version)

    def test_template_ref_parses_name_and_pinned_version(self) -> None:
        assert TemplateRef.parse("electrolyte_preparation") == TemplateRef(
            "electrolyte_preparation"
        )
        assert TemplateRef.parse("electrolyte_preparation@2") == TemplateRef(
            "electrolyte_preparation", 2
        )
        for invalid in ("", "  ", "@1", "electrolyte_preparation@0", "electrolyte_preparation@x"):
            with pytest.raises(InvalidTemplateQuery):
                TemplateRef.parse(invalid)

    def test_seed_loader_reads_versioned_yaml_files(self) -> None:
        templates = TemplateSeedLoader.load(SEED_DIR, TENANT)
        keys = {(t.name, t.version) for t in templates}
        assert keys == {
            ("electrolyte_preparation", 1),
            ("electrolyte_preparation", 2),
            ("electrode_slurry_preparation", 1),
        }
        v2 = self.load_template("electrolyte_preparation", 2)
        assert v2.active is True
        assert v2.display_name() == "电解液配制实验方案"
        assert v2.tenant_id == TENANT
        assert v2.to_summary().template_id == "electrolyte_preparation"
        assert v2.to_summary().version == 2
        assert [p.name for p in v2.to_summary().parameters][:2] == [
            "formulation_name",
            "batch_size_g",
        ]

    def test_seed_loader_rejects_malformed_template_files(self, tmp_path: Path) -> None:
        with pytest.raises(InvalidSeedData):
            TemplateSeedLoader.load(tmp_path, TENANT)
        bad = tmp_path / "bad.yaml"
        bad.write_text("template_id: broken\nversion: 0\ntitle: x\n", encoding="utf-8")
        with pytest.raises(InvalidSeedData):
            TemplateSeedLoader.load(tmp_path, TENANT)
        bad.write_text(
            "template_id: broken\nversion: 1\ntitle: x\nsections: []\n", encoding="utf-8"
        )
        with pytest.raises(InvalidSeedData):
            TemplateSeedLoader.load(tmp_path, TENANT)

    def test_template_body_rejects_invalid_shapes(self) -> None:
        with pytest.raises(InvalidTemplateBody):
            TemplateBody.from_json([])
        with pytest.raises(InvalidTemplateBody):
            TemplateBody.from_json({"title": "", "sections": [{"title": "a"}]})
        with pytest.raises(InvalidTemplateBody):
            TemplateBody.from_json({"title": "t", "sections": []})
        with pytest.raises(InvalidTemplateBody):
            TemplateBody.from_json(
                {
                    "title": "t",
                    "sections": [{"title": "a"}],
                    "parameters": [{"name": "p", "type": "unknown"}],
                }
            )
        with pytest.raises(InvalidTemplateBody):
            TemplateBody.from_json(
                {
                    "title": "t",
                    "sections": [{"title": "a"}],
                    "steps": [{"title": "s", "duration_min": -1}],
                }
            )

    def test_render_plan_expands_sections_steps_and_bill_of_materials(self) -> None:
        template = self.load_template("electrolyte_preparation", 2)
        payload = template.render(FORMULATION_PARAMS)
        assert payload.template_id == "electrolyte_preparation"
        assert payload.template_version == 2
        assert payload.title == "实验方案：高镍三元电解液候选配方 A"
        assert payload.objective == "验证候选配方在高镍三元正极体系中的成膜与循环性能"
        assert [section.title for section in payload.sections] == [
            "实验目的",
            "配方组成",
            "工艺参数",
            "安全注意事项",
            "质量检验",
        ]
        composition = payload.sections[1].content
        assert "碳酸乙烯酯（溶剂，30%）" in composition
        assert "六氟磷酸锂（锂盐，20%）" in composition
        assert payload.sections[2].content == (
            "temperature_c：45；water_content_ppm：12；mixing_time_min：30"
        )
        assert "20 ppm" in payload.sections[4].content
        assert [step.order for step in payload.steps] == [1, 2, 3, 4, 5]
        assert payload.steps[0].title == "原料准备与称量"
        assert "100 g" in payload.steps[0].description
        assert "45 ℃" in payload.steps[1].description
        assert payload.steps[4].title == "水分与电导率检测"
        assert payload.steps[4].duration_min == 15
        assert len(payload.bill_of_materials) == 4
        first = payload.bill_of_materials[0]
        assert first.name == "碳酸乙烯酯"
        assert first.role == "溶剂"
        assert first.ratio == 0.3
        assert first.amount == 30.0
        assert first.unit == "g"
        salt = payload.bill_of_materials[3]
        assert salt.name == "六氟磷酸锂"
        assert salt.role == "锂盐"
        assert salt.amount == 20.0
        assert payload.evidence_refs == ["P-1"]
        assert payload.params["batch_size_g"] == 100

    def test_render_plan_accepts_handoff_formulation_payload_shape(self) -> None:
        template = self.load_template("electrolyte_preparation", 2)
        payload = template.render(
            {
                "formulation_name": "高镍三元电解液候选配方 A",
                "formulation": {
                    "components": [
                        {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.3},
                        {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.2},
                    ],
                    "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                },
                "batch_size_g": 200,
            }
        )
        assert len(payload.bill_of_materials) == 2
        assert payload.bill_of_materials[0].amount == 60.0
        assert "temperature_c：45" in payload.sections[2].content
        assert "45 ℃" in payload.steps[1].description

    def test_render_plan_validates_required_and_typed_parameters(self) -> None:
        template = self.load_template("electrolyte_preparation", 2)
        with pytest.raises(InvalidTemplateQuery) as missing:
            template.render({"components": []})
        assert "配方名称" in missing.value.message
        with pytest.raises(InvalidTemplateQuery):
            template.render({"formulation_name": "A", "batch_size_g": "很多"})
        with pytest.raises(InvalidTemplateQuery):
            template.render({"formulation_name": "A", "target_water_ppm": "低"})
        with pytest.raises(InvalidTemplateQuery):
            RenderRequest.from_request("", {})
        with pytest.raises(InvalidTemplateQuery):
            RenderRequest.from_request("electrolyte_preparation", [])

    def test_render_plan_without_components_keeps_empty_bom_and_placeholders(self) -> None:
        template = self.load_template("electrolyte_preparation", 2)
        payload = template.render({"formulation_name": "空白配方"})
        assert payload.bill_of_materials == []
        assert payload.sections[1].content == "配方名称：空白配方\n（未提供配方组成）"
        assert payload.sections[2].content == "（未提供工艺参数）"
        assert (
            payload.steps[1].description == "将溶剂组分加入干燥容器，在  ℃ 下搅拌  分钟至混合均匀。"
        )

    def test_artifact_card_summary_and_type(self) -> None:
        template = self.load_template("electrolyte_preparation", 2)
        payload = template.render(FORMULATION_PARAMS)
        card = template.to_artifact_card(payload)
        assert card.artifact_type.value == "experiment_plan"
        assert card.title == "实验方案：高镍三元电解液候选配方 A"
        assert "电解液配制实验方案（v2）" in card.summary
        assert "5 个章节" in card.summary
        assert "5 个步骤" in card.summary
        assert "4 项物料" in card.summary
        assert card.payload["bill_of_materials"][0]["name"] == "碳酸乙烯酯"

    def test_template_not_found_is_lookup_error(self) -> None:
        error = TemplateNotFound("missing")
        assert isinstance(error, LookupError)
        assert "missing" in str(error)

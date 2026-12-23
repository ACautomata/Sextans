from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage

ToolFn = Callable[[dict[str, Any]], Any]

DEMO_SCRIPTS = (
    "review_demo",
    "async_demo",
    "compound_demo",
    "molecule_demo",
    "knowledge_demo",
    "formulation_demo",
    "material_demo",
)


class DemoScript:
    """Scripted turns and tools used only by explicit demo/dev-script modes."""

    TURN_BUILDERS = {
        "review_demo": "review_turns",
        "async_demo": "async_turns",
        "compound_demo": "compound_turns",
        "molecule_demo": "molecule_turns",
        "knowledge_demo": "knowledge_turns",
        "formulation_demo": "formulation_turns",
        "material_demo": "material_turns",
    }

    @classmethod
    def turns_for(cls, script: str) -> list[AIMessage] | None:
        builder = cls.TURN_BUILDERS.get(script)
        if builder is None:
            return None
        return getattr(cls, builder)()

    @classmethod
    def tools_for(cls, script: str) -> dict[str, ToolFn]:
        """Demo tools are registered only for the explicit review_demo script."""
        if script == "review_demo":
            return {"compute_properties": cls.compute_properties}
        return {}

    @staticmethod
    def async_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": ["CCO"]},
                        "id": "call-async-demo",
                    }
                ],
            ),
            AIMessage(content="确定性异步核验已完成，计算结果为 42。"),
        ]

    @staticmethod
    def compute_properties(args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "results": [
                {"smiles": smiles, "mw": 100.0 + index}
                for index, smiles in enumerate(args.get("smiles", []))
            ],
        }

    @staticmethod
    def molecule_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "rank_candidates",
                        "args": {
                            "candidates": [
                                {
                                    "molecule_id": "M-001",
                                    "name": "1,3-丙烷磺酸内酯",
                                    "smiles": "O=S1(=O)CCCO1",
                                },
                                {
                                    "molecule_id": "M-002",
                                    "name": "碳酸乙烯酯",
                                    "smiles": "C1COC(=O)O1",
                                },
                                {
                                    "molecule_id": "M-003",
                                    "name": "氟代碳酸乙烯酯",
                                    "smiles": "O=C1OCC(F)O1",
                                },
                            ],
                            "criteria": {
                                "weights": {"homo_ev": -1.0, "lumo_ev": 1.0, "logp": -0.5},
                                "top_k": 3,
                            },
                        },
                        "id": "call-molecule-demo",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "publish_ranked_candidates",
                        "args": {
                            "candidates": [
                                {
                                    "molecule_id": "M-001",
                                    "name": "1,3-丙烷磺酸内酯",
                                    "smiles": "O=S1(=O)CCCO1",
                                },
                                {
                                    "molecule_id": "M-002",
                                    "name": "碳酸乙烯酯",
                                    "smiles": "C1COC(=O)O1",
                                },
                                {
                                    "molecule_id": "M-003",
                                    "name": "氟代碳酸乙烯酯",
                                    "smiles": "O=C1OCC(F)O1",
                                },
                            ],
                            "criteria": {
                                "weights": {"homo_ev": -1.0, "lumo_ev": 1.0, "logp": -0.5},
                                "top_k": 3,
                            },
                        },
                        "id": "call-molecule-publish",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已按 HOMO/LUMO 能级与 logP 对候选分子完成排序，"
                    "请审阅候选分子产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    @staticmethod
    def compound_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "碳酸乙烯酯", "top_k": 5},
                        "id": "call-compound-demo",
                    }
                ],
            ),
            AIMessage(content="已从化合物库检索到相关化合物，并整理了候选清单。"),
        ]

    @staticmethod
    def formulation_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "validate_formulation",
                        "args": {
                            "components": [
                                {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                            ],
                            "process_params": {
                                "temperature_c": 45,
                                "water_content_ppm": 12,
                            },
                            "name": "高镍三元电解液候选配方 A",
                        },
                        "id": "call-formulation-validate",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "validate_and_publish_formulation",
                        "args": {
                            "components": [
                                {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                            ],
                            "process_params": {
                                "temperature_c": 45,
                                "water_content_ppm": 12,
                            },
                            "name": "高镍三元电解液候选配方 A",
                        },
                        "id": "call-formulation-publish",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "find_similar_formulations",
                        "args": {
                            "spec": {
                                "components": [
                                    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                                ],
                                "process_params": {
                                    "temperature_c": 45,
                                    "water_content_ppm": 12,
                                },
                            }
                        },
                        "id": "call-formulation-similar",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_knowledge",
                        "args": {"query": "氟代碳酸乙烯酯 成膜添加剂", "top_k": 5},
                        "id": "call-formulation-knowledge",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已完成候选配方的规则校验与历史相似配方检索，并整理了可追溯的文献依据，"
                    "请审阅候选配方产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    @staticmethod
    def material_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "list_templates",
                        "args": {},
                        "id": "call-material-templates",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "render_experiment_plan",
                        "args": {
                            "template_id": "electrolyte_preparation",
                            "params": {
                                "formulation_name": "高镍三元电解液候选配方 A",
                                "components": [
                                    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                                ],
                                "process_params": {
                                    "temperature_c": 45,
                                    "water_content_ppm": 12,
                                    "mixing_time_min": 30,
                                },
                                "batch_size_g": 100,
                                "evidence_refs": ["P-1"],
                            },
                        },
                        "id": "call-material-render",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已按实验模板生成实验方案，包含章节、步骤与物料清单，"
                    "请审阅实验方案产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    @staticmethod
    def knowledge_turns() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_knowledge",
                        "args": {"query": "成膜添加剂", "top_k": 5},
                        "id": "call-knowledge-demo",
                    }
                ],
            ),
            AIMessage(content="已从知识库检索到相关文献依据，并整理了可追溯的原文位置。"),
        ]

    @staticmethod
    def review_turns() -> list[AIMessage]:
        smiles = [f"C{i}" for i in range(25)]
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": smiles, "properties": ["mw", "logp"]},
                        "id": "call-demo",
                    }
                ],
            ),
            AIMessage(content="批量物性计算已按您的确认完成，常规范围内的结果已整理。"),
        ]

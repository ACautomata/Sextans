from __future__ import annotations

from dataclasses import dataclass

from runtime_app.skills.catalog import ToolCatalog


@dataclass(frozen=True)
class SkillDefinition:
    id: str
    name: str
    description: str
    instructions: str
    bound_tools: tuple[str, ...]


class SkillRegistry:
    """Capability registry: each skill declares the tools it may call."""

    def __init__(self, skills: list[SkillDefinition] | tuple[SkillDefinition, ...]) -> None:
        self._skills: dict[str, SkillDefinition] = {skill.id: skill for skill in skills}

    @classmethod
    def default(cls) -> SkillRegistry:
        return cls(
            [
                SkillDefinition(
                    id="molecule_screening",
                    name="分子筛查",
                    description="从化合物库与文献中筛选满足目标性质的候选分子",
                    instructions="检索化合物库、计算物性并排序候选分子，引用文献依据。",
                    bound_tools=(
                        "search_compounds",
                        "get_compound",
                        "compute_properties",
                        "rank_candidates",
                        "list_corpora",
                        "search_knowledge",
                        "fetch_passage",
                    ),
                ),
                SkillDefinition(
                    id="formulation_screening",
                    name="配方筛查",
                    description="基于候选分子与配方规则校验筛选候选配方",
                    instructions="校验配方硬约束、检索相似配方并引用文献依据。",
                    bound_tools=(
                        "validate_formulation",
                        "find_similar_formulations",
                        "list_corpora",
                        "search_knowledge",
                        "fetch_passage",
                    ),
                ),
                SkillDefinition(
                    id="literature_search",
                    name="文献检索",
                    description="检索文献、专利与内部报告并给出可追溯依据",
                    instructions="按语料检索文献并读取原文片段。",
                    bound_tools=("list_corpora", "search_knowledge", "fetch_passage"),
                ),
                SkillDefinition(
                    id="material_writing",
                    name="实验材料撰写",
                    description="基于实验模板渲染实验方案与物料清单",
                    instructions="列出实验模板并渲染实验方案。",
                    bound_tools=("list_templates", "render_experiment_plan"),
                ),
            ]
        )

    def get(self, skill_id: str) -> SkillDefinition | None:
        return self._skills.get(skill_id)

    def tools_for(self, active_skills: tuple[str, ...] | list[str]) -> frozenset[str]:
        tools: set[str] = set()
        for skill_id in active_skills:
            skill = self._skills.get(skill_id)
            if skill is not None:
                tools.update(skill.bound_tools)
        return frozenset(tools)

    def default_for_stage(self, stage: str) -> tuple[str, ...]:
        defaults = {
            "molecule": ("molecule_screening", "literature_search"),
            "formulation": ("formulation_screening", "literature_search"),
            "material": ("material_writing",),
        }
        return defaults.get(stage, ())

    def validate_bound_tools(self, catalog: ToolCatalog) -> None:
        known = catalog.names()
        for skill in self._skills.values():
            missing = [tool for tool in skill.bound_tools if tool not in known]
            if missing:
                raise ValueError(f"skill {skill.id} binds unknown tools: {missing}")

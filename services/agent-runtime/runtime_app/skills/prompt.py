from __future__ import annotations

from typing import Any

from runtime_app.skills.registry import SkillRegistry

STAGE_NAMES: dict[str, str] = {
    "molecule": "分子筛查",
    "formulation": "配方筛查",
    "material": "实验材料编写",
}


class AgentPromptBuilder:
    """Assembles the stage system prompt with progressive skill disclosure."""

    def __init__(self, skills: SkillRegistry) -> None:
        self._skills = skills

    def build(self, state: dict[str, Any]) -> str:
        stage = str(state.get("stage", "molecule"))
        stage_name = STAGE_NAMES.get(stage, "分子筛查")
        active = list(state.get("active_skills", []))
        lines = [
            "你是电池化工智能工作台的助手，负责理解研发目标、启用能力、发起查询并产出结果。",
            f"当前阶段：{stage_name}。",
            "",
            "## 可用能力（按需启用）",
        ]
        for skill in self._skills.all():
            lines.append(f"- {skill.name}（{skill.id}）：{skill.description}")
        lines.extend(
            [
                "",
                "## 内置工具",
                "- activate_skill(skill_id)：启用一项能力",
                "- deactivate_skill(skill_id)：停用一项能力",
                "当用户要求切换能力或当前能力不足以完成任务时，调用内置工具启用或停用能力，并在回复中说明。",
            ]
        )
        active_sections: list[str] = []
        for skill_id in active:
            skill = self._skills.get(skill_id)
            if skill is None:
                continue
            active_sections.extend(
                [
                    "",
                    f"## 已启用能力：{skill.name}",
                    skill.instructions,
                    f"输入约定：{skill.input_conventions}",
                    f"输出约定：{skill.output_conventions}",
                ]
            )
        if active_sections:
            lines.extend(["", "# 已启用能力完整说明", *active_sections])
        return "\n".join(lines)

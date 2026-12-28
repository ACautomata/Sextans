from __future__ import annotations

import json
from typing import Any

from sextans.contracts import ActorKind

from runtime.app.skills.registry import SkillRegistry

STAGE_NAMES: dict[str, str] = {
    "molecule": "分子筛查",
    "formulation": "配方筛查",
    "material": "实验材料编写",
}


class AgentPromptBuilder:
    """Assembles the stage system prompt with progressive skill disclosure."""

    def __init__(self, skills: SkillRegistry, interface_prompt: str = "") -> None:
        self._skills = skills
        self._interface_prompt = interface_prompt

    def build(self, state: dict[str, Any]) -> str:
        stage = state.get("stage")
        stage_name = STAGE_NAMES.get(str(stage), "") if stage else ""
        active = list(state.get("active_skills", []))
        lines = [
            "你是电池化工智能工作台的助手，负责理解研发目标、启用能力、发起查询并产出结果。",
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
                "- memory_hot_note_read(session_id)：仅在你主动需要时读取自己维护的热点笔记",
                "- memory_hot_note_update(session_id, expected_version, content):"
                "读取后按版本修订自己的热点笔记",
                "热点笔记是 Agent 摘要而非原始事实。系统不会自动读取、总结或注入热点；"
                "详细检索经验由你自行记录并按需读取。",
                "- memory_index_create / memory_index_revise：主动为重要原始记录建立或修订索引",
                "- memory_index_query / memory_raw_record_read："
                "显式按 UUID 查询索引并读回完整原始事实",
                "索引与 SQL 摘要不是核验凭证；不自动建索引、召回或执行笔记 SQL。",
            ]
        )
        if state.get("stage") is None and not ActorKind.is_teammate(state.get("actor_kind")):
            lines.extend(
                [
                    "",
                    "## 生成界面",
                    "- generate_interface(descriptor)：当需要把查询记录的结果表、对比、"
                    "图表、文献依据、3D 分子视图，或产物（候选分子、候选配方、实验方案）内容"
                    "展示给用户时，或需要为热点笔记、记忆索引、活动时间线、团队看板、"
                    "审核/核验明细生成只读明细界面时，调用该工具生成只读界面描述。",
                    "查询记录的结果表、对比、图表与文献依据使用受控组件（如 Table、Chart、Quote）"
                    "呈现：由你把来源查询记录中的数值、单位、SMILES 与文献依据"
                    "逐字转写进受控组件参数"
                    "（文献依据可用 Quote 保留原文摘录与出处），不得补写、四舍五入或编造；"
                    "并在 descriptor.source_tool_call_ids 标注来源查询记录的工具调用编号数组"
                    '（取自已完成查询工具调用的 tool_call_id，例如 ["call-search-1"]），'
                    "不得留空或编造编号；查询记录的新界面不再使用自由视图或 dataRef，"
                    "宿主也不会通过 dataRef 向新界面注入查询记录数据。"
                    "产物（候选分子、候选配方、实验方案）的数值、结构（分子式、SMILES）、配比、"
                    "工艺参数、章节、步骤与物料清单由你从权威产物或查询工具返回结果"
                    "（如 artifact_card 中的产物载荷）逐字转写进受控组件"
                    "（如 Table、Card、Text、Quote）参数，"
                    "不得补写、四舍五入或编造；"
                    "并在 descriptor.source_tool_call_ids 标注产生该产物的"
                    "工具调用或来源查询记录的 tool_call_id（单个产物界面优先只标注一个产物对应的"
                    "来源编号以便绑定到对应产物卡片）；新产物展示不使用自由视图或 dataRef，"
                    "宿主不会通过 dataRef 向新界面注入产物数据；"
                    "三维分子视图使用受控组件 Molecule3D（参数 atoms、bonds 分别对应 "
                    "conformer.atoms 的 element、x、y、z 与 conformer.bonds 的 "
                    "a、b、order、aromatic）：由你从查询结果逐字转写进组件参数，并在 "
                    "descriptor.source_tool_call_ids 标注来源查询记录的工具调用编号，"
                    "三维视图不使用自由视图或 dataRef，宿主也不注入构象数据。"
                    "当用户讨论分子结构、候选分子含结构信息（如 SMILES），或查询已返回权威构象、"
                    "或物性查询可获取构象时，应主动判断是否适合提供 3D 分子视图：适合时主动调用 "
                    "generate_interface 生成三维受控视图，不要等待用户明确要求；"
                    "若当前查询记录还没有权威构象，先调用 compute_properties 并设置 "
                    "include_conformer=true，再从返回的 conformer 逐字转写 atoms 与 bonds。"
                    "不得自行生成坐标、四舍五入或由结构文本推导几何；"
                    "查询记录没有 conformer 或带 conformer_error 时，用中文说明（可将 "
                    "conformer_error.message 或「暂无可用的权威构象数据」作为 Molecule3D 的 "
                    "message "
                    "并传空 atoms，或用 Text 组件），不得展示示意几何。",
                    "- descriptor 的可选 surface 字段指定展示区域："
                    "message（默认，消息流）、hot_note、memory_index、"
                    "activity_timeline、team_board、review_detail、validation_detail。"
                    "上下文或协作区域的明细界面必须用自由视图的 dataRef 引用对应的"
                    "当前任务权威记录（如 hot_note:<任务 id>、"
                    "review_record:<任务 id>、validation_report:<任务 id>）。",
                    "界面程序只用于只读展示，不得替代审核结论、核验状态、团队任务状态、"
                    "产物编辑/确认/发布等原生控件与状态。",
                    "界面生成被拒时会返回中文业务理由与 retryable/retry_hint：当 retryable 为真时可"
                    "按理由修改界面程序后重试；达到重试上限或无法修正时请直接用中文文字说明结果，"
                    "不要反复调用同一被拒界面。",
                    *(["", self._interface_prompt] if self._interface_prompt else []),
                ]
            )
        if stage_name:
            lines.insert(1, f"当前历史阶段：{stage_name}。此会话仅供只读查看。")
        else:
            lines.insert(
                1,
                "这是一个持续的研发任务主会话。分子、配方、文献与实验材料是可自由组合的活动，"
                "可按新约束修订先前计划，不存在固定阶段或活动顺序。",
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
        handoff = state.get("handoff_context")
        if isinstance(handoff, dict) and handoff:
            lines.extend(
                [
                    "",
                    "# 交接文档（来自上级会话）",
                    "你只能看到这份交接文档与其中引用的产物，不能读取上级会话的聊天记录。",
                    f"任务说明：{handoff.get('prompt', '')}",
                ]
            )
            if handoff.get("instruction"):
                lines.append(f"交接说明：{handoff['instruction']}")
            payload = handoff.get("payload") or {}
            lines.append("结构化数据：" + json.dumps(payload, ensure_ascii=False, default=str))
            refs = handoff.get("artifact_refs") or []
            if refs:
                lines.append("引用产物（可按引用只读查看）：" + ", ".join(str(r) for r in refs))
            skills = handoff.get("suggested_skills") or []
            if skills:
                lines.append("建议启用能力：" + ", ".join(str(s) for s in skills))
        return "\n".join(lines)

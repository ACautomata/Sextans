from __future__ import annotations

import json
import re
from typing import Any, TypedDict
from uuid import UUID

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from sextans.contracts import (
    HandoffDraft,
    HandoffDraftContextReport,
    HandoffDraftOutput,
    HandoffPayloadValidator,
    StageChain,
)

from runtime.app.context import ContextBudget
from runtime.app.handoff.draft_context import HandoffDraftContextBuilder
from runtime.app.skills.registry import SkillRegistry

STAGE_NAMES: dict[str, str] = {
    "molecule": "分子筛查",
    "formulation": "配方筛查",
    "material": "实验材料编写",
}

FENCED_JSON_PATTERN = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


class HandoffDraftError(Exception):
    """Raised when the handoff_draft node cannot produce a valid draft."""


class HandoffDraftUnavailable(HandoffDraftError):
    """Raised when the session thread has no state or cannot hand off."""


class HandoffDraftState(TypedDict, total=False):
    messages: list[Any]
    stage: str
    active_skills: list[str]
    artifacts: list[str]
    instruction: str
    output: dict[str, Any]
    context_report: dict[str, Any]


class HandoffDraftNode:
    """Dedicated node that reads the current state and produces a handoff draft via the LLM.

    It never appends to the conversation messages; its output is returned out of band.
    """

    def __init__(
        self, llm: BaseChatModel, context_budget: ContextBudget | None = None
    ) -> None:
        self._llm = llm
        self._context_builder = HandoffDraftContextBuilder(
            context_budget or ContextBudget()
        )

    @staticmethod
    def build_system_prompt(state: HandoffDraftState) -> str:
        stage = str(state.get("stage", "molecule"))
        to_stage = StageChain.next_stage(stage) or ""
        schema = json.dumps(HandoffDraftOutput.model_json_schema(), ensure_ascii=False)
        artifacts = list(state.get("artifacts", []))
        lines = [
            "你是电池化工智能工作台的助手，现在需要把当前会话的结论整理成一份交接文档草稿。",
            f"当前阶段：{STAGE_NAMES.get(stage, stage)}；"
            f"目标阶段：{STAGE_NAMES.get(to_stage, to_stage)}。",
            "交接文档是下游会话唯一能看到的上下文：下游只能看到任务说明、结构化数据、引用的产物与建议启用的能力，"
            "看不到当前会话的聊天记录。",
            "请只输出一个 JSON 对象，字段符合下面的 JSON Schema：",
            schema,
            "要求：",
            "- prompt 写给下游会话的任务说明，使用化工领域语言，不出现模型、框架等技术术语。",
            "- payload 必须符合目标阶段的类型化结构：",
            "  - 分子筛查→配方筛查：{ candidates: [{ molecule_id, smiles, name, properties, "
            "rank, rationale }], criteria, evidence_refs }",
            "  - 配方筛查→实验材料编写：{ formulation: { components: [{ name, role, ratio }], "
            "process_params }, validation_report, evidence_refs }",
            "- artifact_refs 只能从当前会话已有产物中选择："
            + (", ".join(artifacts) if artifacts else "（暂无产物）"),
            "- suggested_skills 从可用能力中选择，使用能力标识。",
            "- redaction_notes 记录被剔除的敏感信息类别（如凭据、个人联系方式）；"
            "不要包含任何凭据或个人敏感信息。",
            "- 会话内容可能经过压缩摘录或截断：只依据已提供的信息生成草稿，"
            "不要假设或声称覆盖了未提供的内容。",
        ]
        return "\n".join(lines)

    @staticmethod
    def parse_output(text: str) -> HandoffDraftOutput:
        raw = text.strip()
        match = FENCED_JSON_PATTERN.search(raw)
        if match:
            raw = match.group(1).strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end < start:
            raise HandoffDraftError("handoff draft output is not JSON")
        try:
            data = json.loads(raw[start : end + 1])
        except json.JSONDecodeError as exc:
            raise HandoffDraftError("handoff draft output is not valid JSON") from exc
        try:
            return HandoffDraftOutput.model_validate(data)
        except Exception as exc:
            raise HandoffDraftError("handoff draft output does not match schema") from exc

    async def run(self, state: HandoffDraftState) -> dict[str, Any]:
        system = self.build_system_prompt(state)
        messages = list(state.get("messages", []))
        instruction = str(state.get("instruction", "")).strip()
        ask = (
            f"交接说明：{instruction}\n请生成交接文档草稿。"
            if instruction
            else "请生成交接文档草稿。"
        )
        context = self._context_builder.build(
            system, messages, suffix=(HumanMessage(content=ask),)
        )
        response = await self._llm.ainvoke(
            [SystemMessage(content=context.system_prompt), *context.messages]
        )
        content = response.content
        if isinstance(content, list):
            text = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        else:
            text = str(content)
        output = self.parse_output(text)
        return {
            "output": output.model_dump(mode="json"),
            "context_report": context.report.model_dump(mode="json"),
        }


class HandoffDraftGraph:
    """Single-node graph for handoff drafting; compiled without a checkpointer."""

    def __init__(
        self, llm: BaseChatModel, context_budget: ContextBudget | None = None
    ) -> None:
        self._node = HandoffDraftNode(llm, context_budget=context_budget)

    async def _handoff_draft_node(self, state: HandoffDraftState) -> dict[str, Any]:
        return await self._node.run(state)

    def compile(self):
        graph = StateGraph(HandoffDraftState)
        graph.add_node("handoff_draft", self._handoff_draft_node)
        graph.add_edge(START, "handoff_draft")
        graph.add_edge("handoff_draft", END)
        return graph.compile()


class HandoffDraftRunner:
    """Reads the session thread's current state and runs the handoff_draft node on it."""

    def __init__(self, graph: Any, draft_graph: Any, skills: SkillRegistry) -> None:
        self._graph = graph
        self._draft_graph = draft_graph
        self._skills = skills

    @staticmethod
    def _config(session_id: UUID) -> dict[str, Any]:
        return {"configurable": {"thread_id": str(session_id)}}

    async def draft(self, session_id: UUID, instruction: str) -> HandoffDraft:
        snapshot = await self._graph.aget_state(self._config(session_id))
        values = snapshot.values or {}
        messages = list(values.get("messages") or [])
        if not messages:
            raise HandoffDraftUnavailable("session has no conversation state")
        stage = str(values.get("stage") or "molecule")
        to_stage = StageChain.next_stage(stage)
        if to_stage is None:
            raise HandoffDraftUnavailable("stage has no handoff target")
        artifacts = [str(item) for item in values.get("artifacts") or []]
        result = await self._draft_graph.ainvoke(
            {
                "messages": messages,
                "stage": stage,
                "active_skills": list(values.get("active_skills") or []),
                "artifacts": artifacts,
                "instruction": instruction,
            }
        )
        output = HandoffDraftOutput.model_validate(result.get("output") or {})
        context_report = HandoffDraftContextReport.model_validate(
            result.get("context_report") or {}
        )
        try:
            payload = HandoffPayloadValidator.validate(stage, to_stage, output.payload)
        except ValueError as exc:
            raise HandoffDraftError(str(exc)) from exc
        artifact_refs = [ref for ref in output.artifact_refs if ref in artifacts]
        suggested = [skill for skill in output.suggested_skills if self._skills.get(skill)]
        if not suggested:
            suggested = list(self._skills.default_for_stage(to_stage))
        return HandoffDraft(
            from_stage=stage,
            to_stage=to_stage,
            instruction=instruction,
            prompt=output.prompt,
            payload=payload,
            artifact_refs=artifact_refs,
            suggested_skills=suggested,
            redaction_notes=list(output.redaction_notes),
            context_report=context_report,
        )

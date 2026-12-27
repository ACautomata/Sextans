from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from sextans.contracts import InterfaceDescriptor, PresentationDecision

from runtime.app.presentation.model import (
    PRESENTATION_CLASSIFIER_MARKER,
    PresentationContext,
    PresentationOutcome,
)
from runtime.app.presentation.reason import PresentationReasonGuard


class LlmPresentationClassifier:
    """Pluggable LLM classifier producing allow / downgrade / deny with business reasons."""

    SYSTEM_PROMPT = (
        f"{PRESENTATION_CLASSIFIER_MARKER}\n"
        "你是电池化工研发工作台的呈现决策审核器。"
        "请判断主助手为当前研发任务生成的界面描述是否适合展示给用户。\n"
        "待审界面描述与任务信息会以 JSON 给出。只输出一个 JSON 对象，"
        "不要输出 Markdown 代码围栏或其他文字。\n"
        "路由要求：数据关键内容（候选分子、候选配方、实验方案、查询结果表、对比、"
        "图表与文献依据）应通过自由视图并使用 dataRef 引用当前研发任务的权威记录"
        "（产物引用形如 artifact:<产物 id>）来读取；受控组件只用于标题、说明、"
        "布局等非数据关键展示。\n"
        "决策只能是以下三种之一：\n"
        "- allow：界面只读、与当前研发任务相关、来源清楚，适合以富展示呈现，"
        "且数据关键内容通过自由视图与 dataRef 读取权威记录；"
        "查询记录的结果表、对比、图表与文献依据属于数据关键展示，应由自由视图通过 "
        "dataRef（例如 query_record:<记录编号>）读取权威载荷，"
        "逐项展示其中的数值与文献依据并保留原文来源；"
        "产物（候选分子、候选配方、实验方案）等内容也应由自由视图通过 dataRef"
        "（例如 artifact:<产物 id>）读取权威记录。\n"
        "- downgrade：展示存在不确定性，或内容过长、过于复杂，不适合完整渲染，"
        "改回纯文本或原有表格更稳妥；数据关键展示（查询结果表、对比、图表、文献依据、"
        "候选分子、候选配方、实验方案）未通过自由视图与 dataRef 读取权威记录，"
        "而改用受控组件或程序字面量转写科学数值、结构、配比、工艺参数、步骤或文献依据时，"
        "也应降级。\n"
        "- deny：展示违反只读约束、试图改写审核或核验等关键状态、把猜测当作任务事实、"
        "编造数值或文献依据、补写或改写或替换或合并文献条目与来源信息，或超出允许范围。\n"
        "理由使用面向业务人员的一句中文，不使用框架名、技术缩写、内部规则代号"
        "或审核器自身名称。\n"
        '输出格式：{"decision": "allow|downgrade|deny", "reason": "一句中文理由"}'
    )
    FENCE_PATTERN = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

    def __init__(self, llm: BaseChatModel, *, model_name: str | None = None) -> None:
        self._llm = llm
        self._model_name = model_name or getattr(llm, "model_name", None)

    async def classify(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome:
        payload = {
            "descriptor": descriptor.model_dump(mode="json"),
            "task": {
                "session_id": context.session_id,
                "actor_kind": context.actor_kind,
            },
        }
        response = await self._llm.ainvoke(
            [
                SystemMessage(content=self.SYSTEM_PROMPT),
                HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
            ]
        )
        return self._parse(self._text_of(response.content))

    @staticmethod
    def _text_of(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        return str(content)

    def _parse(self, raw: str) -> PresentationOutcome:
        cleaned = self.FENCE_PATTERN.sub("", raw).strip()
        try:
            data = json.loads(cleaned)
            if not isinstance(data, dict):
                raise ValueError("classifier output is not an object")
            decision = PresentationDecision(str(data["decision"]).strip().lower())
            reason = str(data.get("reason") or "").strip()
        except (ValueError, KeyError, TypeError):
            return self._unparseable()
        if not reason:
            reason = PresentationReasonGuard.default_reason(decision)
        return PresentationOutcome(
            decision=decision,
            reason=reason,
            rule="presentation_classifier",
            source="classifier",
            classifier=self._model_name,
        )

    def _unparseable(self) -> PresentationOutcome:
        return PresentationOutcome(
            decision=PresentationDecision.DOWNGRADE,
            reason="自动呈现审核未返回有效结果，已降级为文字说明",
            rule="presentation_classifier",
            code="CLASSIFIER_UNPARSEABLE",
            source="classifier_unparseable",
            classifier=self._model_name,
        )


class ScriptedPresentationClassifier:
    """Deterministic stand-in for the LLM presentation classifier in scripted mode and tests."""

    DEFAULT_REASON = "界面展示符合当前任务范围"

    def __init__(self, outcome: PresentationOutcome | None = None) -> None:
        self._outcome = outcome

    async def classify(
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationOutcome:
        outcome = self._outcome or PresentationOutcome(
            decision=PresentationDecision.ALLOW,
            reason=self.DEFAULT_REASON,
            rule="presentation_classifier",
        )
        return replace(
            outcome,
            source=outcome.source or "classifier",
            classifier=outcome.classifier or "scripted",
        )

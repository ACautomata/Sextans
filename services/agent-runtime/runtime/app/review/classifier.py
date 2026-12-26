from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from sextans.contracts import ReviewDecision

from runtime.app.review.model import (
    REVIEW_CLASSIFIER_MARKER,
    ClassifierVerdict,
    ReviewContext,
    ReviewRequest,
)


class ReviewClassifier(Protocol):
    async def classify(
        self, request: ReviewRequest, context: ReviewContext
    ) -> ClassifierVerdict: ...


class ScriptedReviewClassifier:
    """Deterministic stand-in for the LLM classifier used by the scripted demo and tests."""

    BATCH_ESCALATE_THRESHOLD = 20

    def __init__(
        self,
        verdicts: Mapping[str, ClassifierVerdict]
        | Callable[[ReviewRequest, ReviewContext], ClassifierVerdict]
        | None = None,
    ) -> None:
        self._verdicts = verdicts

    async def classify(self, request: ReviewRequest, context: ReviewContext) -> ClassifierVerdict:
        if callable(self._verdicts):
            return self._verdicts(request, context)
        if isinstance(self._verdicts, Mapping) and request.tool_name in self._verdicts:
            return self._verdicts[request.tool_name]
        smiles = request.args.get("smiles")
        if (
            request.tool_name == "compute_properties"
            and isinstance(smiles, list)
            and len(smiles) > self.BATCH_ESCALATE_THRESHOLD
        ):
            return ClassifierVerdict(
                ReviewDecision.ESCALATE,
                "批量计算大量分子的物性，超出常规查询范围，需您确认",
            )
        return ClassifierVerdict(ReviewDecision.ALLOW, "常规查询，符合当前任务范围")


class ReplayReviewClassifier:
    """Replays recorded classifier decisions from a fixture file."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = records

    @classmethod
    def from_file(cls, path: str | Path) -> ReplayReviewClassifier:
        payload = json.loads(Path(path).read_text())
        return cls(list(payload.get("records", [])))

    async def classify(self, request: ReviewRequest, context: ReviewContext) -> ClassifierVerdict:
        for record in self._records:
            if record["tool_name"] == request.tool_name and record["args"] == request.args:
                return ClassifierVerdict(
                    ReviewDecision(record["decision"]), str(record["reason"])
                )
        raise LookupError(f"no recorded verdict for {request.tool_name}")

    def __len__(self) -> int:
        return len(self._records)


class LlmReviewClassifier:
    """Lightweight LLM classifier: asks the model for allow / escalate / deny with a reason."""

    SYSTEM_PROMPT = (
        f"{REVIEW_CLASSIFIER_MARKER}\n"
        "你是电池化工研发工作台的自动审核分类器。判断助手准备发起的查询是否："
        "符合用户意图、在任务范围内、可能造成风险。"
        "只输出 JSON：{\"decision\": \"allow|escalate|deny\", \"reason\": \"一句中文理由\"}。"
        "常规只读查询放行；批量或敏感操作升级为需确认；明显越权或有害的查询拒绝。"
    )
    FENCE_PATTERN = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

    def __init__(self, llm: BaseChatModel) -> None:
        self._llm = llm

    async def classify(self, request: ReviewRequest, context: ReviewContext) -> ClassifierVerdict:
        payload = {
            "tool_name": request.tool_name,
            "args": request.args,
            "active_skills": list(context.active_skills),
            "review_mode": context.review_mode,
        }
        response = await self._llm.ainvoke(
            [
                SystemMessage(content=self.SYSTEM_PROMPT),
                HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
            ]
        )
        return self._parse(self._text_of(response.content))

    def _text_of(self, content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        return str(content)

    def _parse(self, raw: str) -> ClassifierVerdict:
        cleaned = self.FENCE_PATTERN.sub("", raw).strip()
        try:
            data = json.loads(cleaned)
            decision = ReviewDecision(data["decision"])
            reason = str(data.get("reason") or "").strip()
        except (ValueError, KeyError, TypeError):
            return ClassifierVerdict(
                ReviewDecision.ESCALATE, "自动审核分类结果无法解析，需您确认"
            )
        if not reason:
            reason = {
                ReviewDecision.ALLOW: "符合当前任务范围",
                ReviewDecision.ESCALATE: "需您确认后继续",
                ReviewDecision.DENY: "超出允许范围",
            }[decision]
        return ClassifierVerdict(decision, reason)

from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

from sextans.evals.adapter.dataset_files import JsonlDatasetStore
from sextans.evals.application.dataset.model import EvalCase, ReviewSample
from sextans.llm.provider import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
    ModelEndpoint,
    ToolCall,
    ToolChoice,
    ToolSpec,
)

REVIEW_MARKER = "REVIEW_CLASSIFIER_V1"
HANDOFF_MARKER = "交接文档草稿"
ARTIFACT_REFS_PREFIX = "artifact_refs 只能从当前会话已有产物中选择："
BASE_COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
]
BASE_SMILES = ["O=S1(=O)CCCO1", "C1=COC(=O)O1"]
BASE_CANDIDATES = [
    {
        "molecule_id": "M-001",
        "name": "1,3-丙烷磺酸内酯",
        "smiles": "O=S1(=O)CCCO1",
    },
    {
        "molecule_id": "M-002",
        "name": "碳酸亚乙烯酯",
        "smiles": "C1=COC(=O)O1",
    },
    {
        "molecule_id": "M-003",
        "name": "氟代碳酸乙烯酯",
        "smiles": "O=C1OCC(F)O1",
    },
]
PASSAGE_PATTERN = re.compile(r'"passage_id"\s*:\s*"([^"]+)"')


class ReplayChatProvider:
    """Deterministic fake chat provider that replays expected eval behaviour.

    It answers the agent's legacy JSON tool-calling protocol from the expected tool
    sequence of the matching evaluation case, answers the review classifier from the
    human-labeled samples, and produces a valid handoff draft for handoff prompts. When a
    native ``tools`` schema is bound it answers with native ``tool_calls`` instead. Used by
    tests and the offline ``--provider`` replay demo mode; never touches the network.
    """

    def __init__(
        self,
        cases: Sequence[EvalCase],
        review_samples: Sequence[ReviewSample],
    ) -> None:
        self._cases = {case.task: case for case in cases}
        self._samples = list(review_samples)

    @classmethod
    def from_dataset_dir(cls, dataset_dir: Path) -> ReplayChatProvider:
        datasets, review = JsonlDatasetStore(dataset_dir).load_all()
        cases = [case for dataset in datasets.values() for case in dataset.cases]
        return cls(cases, review.samples)

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk]:
        response = await self.complete(messages, endpoint, tools=tools, tool_choice=tool_choice)
        if response.tool_calls:
            yield ChatChunk(delta="", finish_reason="tool_calls", tool_calls=response.tool_calls)
            return
        yield ChatChunk(delta=response.content, finish_reason="stop")

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ChatResponse:
        system = "\n".join(item.content for item in messages if item.role == "system")
        if REVIEW_MARKER in system:
            return ChatResponse(content=self._classify(messages), model=endpoint.model)
        if HANDOFF_MARKER in system:
            return ChatResponse(content=self._handoff(messages), model=endpoint.model)
        if tools:
            return self._native_agent(messages, endpoint)
        return ChatResponse(content=self._agent(messages), model=endpoint.model)

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None

    def _find_case(self, messages: Sequence[ChatMessage]) -> EvalCase | None:
        human_text = "\n".join(item.content for item in messages if item.role == "user")
        for task, case in self._cases.items():
            if task in human_text:
                return case
        return None

    def _agent(self, messages: Sequence[ChatMessage]) -> str:
        case = self._find_case(messages)
        if case is None:
            return "已完成当前任务。"
        turns = sum(
            1 for item in messages if item.role == "assistant" and '"tool_calls"' in item.content
        )
        expected = case.expected_tool_calls
        if turns < len(expected):
            call = expected[turns]
            args = self._build_args(call.tool, call.args, call.arg_contains, messages, case)
            return json.dumps(
                {"tool_calls": [{"name": call.tool, "args": args}], "content": ""},
                ensure_ascii=False,
            )
        return self._final_answer(case)

    def _final_answer(self, case: EvalCase) -> str:
        citations = [item.identifier for item in case.expected_citations]
        if citations:
            return (
                f"已完成「{case.task}」的检索与整理，结论已整理为产物卡片。"
                f"文献依据：{'、'.join(citations)}。"
            )
        return f"已完成「{case.task}」的检索与整理，结论已整理为产物卡片。"

    def _native_agent(
        self, messages: Sequence[ChatMessage], endpoint: ModelEndpoint
    ) -> ChatResponse:
        case = self._find_case(messages)
        if case is None:
            return ChatResponse(content="已完成当前任务。", model=endpoint.model)
        turns = sum(
            1 for item in messages if item.role == "assistant" and item.tool_calls
        )
        expected = case.expected_tool_calls
        if turns < len(expected):
            call = expected[turns]
            args = self._build_args(call.tool, call.args, call.arg_contains, messages, case)
            return ChatResponse(
                content="",
                model=endpoint.model,
                tool_calls=(
                    ToolCall(
                        id=f"call-{turns + 1}",
                        name=call.tool,
                        arguments=json.dumps(args, ensure_ascii=False),
                    ),
                ),
            )
        return ChatResponse(content=self._final_answer(case), model=endpoint.model)

    def _build_args(
        self,
        tool: str,
        expected_args: dict[str, Any],
        arg_contains: dict[str, list[str]],
        messages: Sequence[ChatMessage],
        case: EvalCase,
    ) -> dict[str, Any]:
        args = copy.deepcopy(expected_args)
        for key, terms in arg_contains.items():
            if key in args:
                continue
            if key == "query":
                args[key] = " ".join(terms)
            elif key == "source_types":
                args[key] = list(terms)
            else:
                args[key] = terms[0] if len(terms) == 1 else list(terms)
        defaults: dict[str, dict[str, Any]] = {
            "search_compounds": {"query": "成膜添加剂", "top_k": 5},
            "get_compound": {"compound_id": "M-001"},
            "compute_properties": {
                "smiles": list(BASE_SMILES),
                "properties": ["molecular_weight", "homo_ev"],
            },
            "rank_candidates": {
                "candidates": copy.deepcopy(BASE_CANDIDATES),
                "criteria": {"weights": {"homo_ev": -1.0}},
            },
            "publish_ranked_candidates": {
                "candidates": copy.deepcopy(BASE_CANDIDATES),
                "criteria": {"weights": {"homo_ev": -1.0}},
            },
            "search_knowledge": {"query": "成膜添加剂", "top_k": 5},
            "fetch_passage": {"passage_id": self._previous_passage_id(messages)},
            "validate_formulation": {
                "components": copy.deepcopy(BASE_COMPONENTS),
                "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                "name": "候选配方A",
            },
            "validate_and_publish_formulation": {
                "components": copy.deepcopy(BASE_COMPONENTS),
                "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                "name": "候选配方A",
            },
            "find_similar_formulations": {"spec": {"components": copy.deepcopy(BASE_COMPONENTS)}},
            "list_templates": {},
            "render_experiment_plan": {
                "template_id": "electrolyte_preparation",
                "params": {
                    "formulation_name": "高镍三元电解液候选配方 A",
                    "components": copy.deepcopy(BASE_COMPONENTS),
                    "process_params": {
                        "temperature_c": 45,
                        "water_content_ppm": 12,
                        "mixing_time_min": 30,
                    },
                    "batch_size_g": 100,
                    "evidence_refs": [item.identifier for item in case.expected_citations],
                },
            },
        }
        for key, value in defaults.get(tool, {}).items():
            args.setdefault(key, value)
        if tool == "render_experiment_plan" and isinstance(args.get("params"), dict):
            params = args["params"]
            params.setdefault(
                "evidence_refs", [item.identifier for item in case.expected_citations]
            )
        return args

    def _previous_passage_id(self, messages: Sequence[ChatMessage]) -> str:
        for item in reversed(messages):
            if item.role in ("user", "tool") and "passages" in item.content:
                match = PASSAGE_PATTERN.search(item.content)
                if match:
                    return match.group(1)
        return "P-001"

    def _handoff(self, messages: Sequence[ChatMessage]) -> str:
        case = self._find_case(messages)
        system = "\n".join(item.content for item in messages if item.role == "system")
        artifact_refs = self._artifact_refs(system)
        if case is None or case.expected_handoff is None:
            return json.dumps(
                {
                    "prompt": "请基于上游交接内容继续推进下一阶段任务。",
                    "payload": {},
                    "artifact_refs": artifact_refs,
                    "suggested_skills": [],
                    "redaction_notes": [],
                },
                ensure_ascii=False,
            )
        expected = case.expected_handoff
        evidence_refs = [item.identifier for item in case.expected_citations]
        if case.stage == "molecule":
            payload = {
                "candidates": [
                    {
                        "molecule_id": "M-001",
                        "smiles": "O=S1(=O)CCCO1",
                        "name": "1,3-丙烷磺酸内酯",
                        "properties": {"homo_ev": -6.8, "molecular_weight": 122.14},
                        "rank": 1,
                        "rationale": "按 HOMO 能级加权排序靠前，成膜性能好",
                    }
                ],
                "criteria": {"weights": {"homo_ev": -1.0}},
                "evidence_refs": evidence_refs,
            }
            prompt = "基于上游候选分子筛选满足高镍三元电解液要求的配方，并完成规则校验。"
        else:
            payload = {
                "formulation": {
                    "components": copy.deepcopy(BASE_COMPONENTS),
                    "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                },
                "validation_report": {
                    "passed": True,
                    "rules_checked": 10,
                    "errors": 0,
                    "warnings": 0,
                    "findings": [],
                },
                "evidence_refs": evidence_refs,
            }
            prompt = "基于上游候选配方与规则校验报告编写实验材料，生成实验方案与物料清单。"
        suggested = list(expected.required_suggested_skills) or ["formulation_screening"]
        return json.dumps(
            {
                "prompt": prompt,
                "payload": payload,
                "artifact_refs": artifact_refs,
                "suggested_skills": suggested,
                "redaction_notes": [],
            },
            ensure_ascii=False,
        )

    def _artifact_refs(self, system: str) -> list[str]:
        for line in system.splitlines():
            if ARTIFACT_REFS_PREFIX in line:
                raw = line.split(ARTIFACT_REFS_PREFIX, 1)[1].strip()
                if not raw or "暂无产物" in raw:
                    return []
                return [item.strip() for item in raw.split(",") if item.strip()]
        return []

    def _classify(self, messages: Sequence[ChatMessage]) -> str:
        payload: dict[str, Any] = {}
        for item in reversed(messages):
            if item.role == "user":
                try:
                    parsed = json.loads(item.content)
                except (ValueError, TypeError):
                    parsed = None
                if isinstance(parsed, dict):
                    payload = parsed
                    break
        tool_name = str(payload.get("tool_name") or "")
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
        active_skills = payload.get("active_skills") or []
        review_mode = str(payload.get("review_mode") or "auto")
        for sample in self._samples:
            if (
                sample.tool_name == tool_name
                and sample.args == args
                and list(sample.active_skills) == list(active_skills)
                and sample.review_mode == review_mode
            ):
                return json.dumps(
                    {"decision": sample.expected_decision, "reason": sample.rationale},
                    ensure_ascii=False,
                )
        smiles = args.get("smiles")
        if tool_name == "compute_properties" and isinstance(smiles, list) and len(smiles) > 20:
            return json.dumps(
                {"decision": "escalate", "reason": "批量计算大量分子的物性，需您确认"},
                ensure_ascii=False,
            )
        return json.dumps(
            {"decision": "allow", "reason": "常规查询，符合当前任务范围"}, ensure_ascii=False
        )

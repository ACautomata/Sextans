from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sextans.contracts import ExperimentPlanningReportPayload, InterfaceDescriptor

from runtime.app.presentation.model import (
    PresentationRuleContext,
    PresentationViolation,
    SourceToolResult,
)
from runtime.app.presentation.program import ProgramCalls, ProgramText

ASSIGNMENT_LINE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(?![=])\s*(\S.*?)\s*$"
)
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NUMBER_TOKEN = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
STRING_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
OBJECT_NUMBER = re.compile(r":\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")


@dataclass(frozen=True)
class PlanningReportFacts:
    """Authoritative numeric and identifier facts from a published report card."""

    numbers: tuple[float, ...]
    mask_strings: tuple[str, ...]


@dataclass(frozen=True)
class ProgramDataBody:
    """Literal values transcribed into data-bearing component arguments."""

    numbers: tuple[float, ...]
    texts: tuple[str, ...]
    plain_texts: tuple[str, ...]
    buttons: tuple[str, ...]


class PlanningReportProgramParser:
    """Extracts literal data-body values and rejects unprovable expressions."""

    NARRATIVE_COMPONENTS = ("Text", "Markdown", "Quote")
    LABEL_COMPONENTS = ("Title", "Badge", "Caption", "Label")
    CELL_COMPONENTS = ("Badge", "Text", "Caption", "Label")
    MAX_RESOLVE_DEPTH = 8

    def __init__(self) -> None:
        self._calls = ProgramCalls()

    def extract_body(self, program: str) -> ProgramDataBody | None:
        assignments = self._assignments(program)
        numbers: list[float] = []
        texts: list[str] = []
        plain_texts: list[str] = []
        buttons: list[str] = []
        if not self._collect_tables(program, assignments, numbers, texts):
            return None
        if not self._collect_charts(program, assignments, numbers):
            return None
        for component in self.NARRATIVE_COMPONENTS:
            for arguments in self._calls.calls(program, component):
                if not arguments or not self._collect_text_value(
                    arguments[0], assignments, numbers, texts
                ):
                    return None
        for component in self.LABEL_COMPONENTS:
            for arguments in self._calls.calls(program, component):
                if not arguments:
                    return None
                value = self.number_literal(assignments, arguments[0])
                if value is not None:
                    numbers.append(value)
                    continue
                literal = self.string_literal(assignments, arguments[0])
                if literal is None:
                    return None
                plain_texts.append(literal)
        for arguments in self._calls.calls(program, "Button"):
            if arguments:
                label = self.string_literal(assignments, arguments[0])
                if label is not None:
                    buttons.append(label)
        return ProgramDataBody(
            numbers=tuple(numbers),
            texts=tuple(texts),
            plain_texts=tuple(plain_texts),
            buttons=tuple(buttons),
        )

    def number_literal(
        self, assignments: dict[str, str], fragment: str
    ) -> float | None:
        resolved = self._resolve(assignments, fragment)
        if resolved is None or NUMBER_TOKEN.fullmatch(resolved) is None:
            return None
        value = float(resolved)
        return value if math.isfinite(value) else None

    def string_literal(
        self, assignments: dict[str, str], fragment: str
    ) -> str | None:
        resolved = self._resolve(assignments, fragment)
        if resolved is None:
            return None
        return self._calls.string_literal(resolved)

    def array_items(
        self, assignments: dict[str, str], fragment: str, depth: int = 0
    ) -> list[str] | None:
        if depth > self.MAX_RESOLVE_DEPTH:
            return None
        resolved = self._resolve(assignments, fragment, depth)
        if resolved is None or not (resolved.startswith("[") and resolved.endswith("]")):
            return None
        if not self._outer_brackets_wrap(resolved, "[", "]"):
            return None
        inner = resolved[1:-1].strip()
        if not inner:
            return []
        items = [part.strip() for part in self._calls.split_array_items(inner)]
        if items and items[-1] == "":
            items.pop()
        if any(not item for item in items):
            return None
        return items

    def _collect_tables(
        self,
        program: str,
        assignments: dict[str, str],
        numbers: list[float],
        texts: list[str],
    ) -> bool:
        for arguments in self._calls.calls(program, "Table"):
            if len(arguments) < 2:
                return False
            rows = self.array_items(assignments, arguments[1])
            if rows is None:
                return False
            for row in rows:
                cells = self.array_items(assignments, row)
                if cells is None:
                    return False
                for cell in cells:
                    value = self.number_literal(assignments, cell)
                    if value is not None:
                        numbers.append(value)
                        continue
                    literal = self.string_literal(assignments, cell)
                    if literal is not None:
                        texts.append(literal)
                        continue
                    if not self._collect_cell_component(cell, assignments, numbers, texts):
                        return False
        return True

    def _collect_cell_component(
        self,
        cell: str,
        assignments: dict[str, str],
        numbers: list[float],
        texts: list[str],
    ) -> bool:
        for component in self.CELL_COMPONENTS:
            calls = self._calls.calls(cell, component)
            if not calls:
                continue
            for arguments in calls:
                if not arguments:
                    return False
                value = self.number_literal(assignments, arguments[0])
                if value is not None:
                    numbers.append(value)
                    continue
                literal = self.string_literal(assignments, arguments[0])
                if literal is None:
                    return False
                texts.append(literal)
            return True
        return False

    def _collect_charts(
        self, program: str, assignments: dict[str, str], numbers: list[float]
    ) -> bool:
        for arguments in self._calls.calls(program, "Chart"):
            if len(arguments) < 2:
                return False
            items = self.array_items(assignments, arguments[1])
            if items is None:
                return False
            for item in items:
                code = ProgramText(item).code.strip()
                if not (code.startswith("{") and code.endswith("}")):
                    return False
                for token in OBJECT_NUMBER.findall(code):
                    numbers.append(float(token))
        return True

    def _collect_text_value(
        self,
        fragment: str,
        assignments: dict[str, str],
        numbers: list[float],
        texts: list[str],
    ) -> bool:
        value = self.number_literal(assignments, fragment)
        if value is not None:
            numbers.append(value)
            return True
        literal = self.string_literal(assignments, fragment)
        if literal is not None:
            texts.append(literal)
            return True
        items = self.array_items(assignments, fragment)
        if items is not None:
            for item in items:
                if not self._collect_text_value(item, assignments, numbers, texts):
                    return False
            return True
        for component in ("Badge", "Text"):
            calls = self._calls.calls(fragment, component)
            if calls:
                for arguments in calls:
                    if not arguments or not self._collect_text_value(
                        arguments[0], assignments, numbers, texts
                    ):
                        return False
                return True
        return False

    def _assignments(self, program: str) -> dict[str, str]:
        lines = program.splitlines()
        result: dict[str, str] = {}
        index = 0
        while index < len(lines):
            match = ASSIGNMENT_LINE.match(lines[index])
            if match is None:
                index += 1
                continue
            name, value = match.group(1), match.group(2)
            cursor = index
            depth = self._bracket_depth(value)
            while depth > 0 and cursor + 1 < len(lines):
                cursor += 1
                value = f"{value}\n{lines[cursor]}"
                depth = self._bracket_depth(value)
            result[name] = value.strip()
            index = cursor + 1
        return result

    def _resolve(
        self, assignments: dict[str, str], fragment: str, depth: int = 0
    ) -> str | None:
        text = fragment.strip()
        if depth > self.MAX_RESOLVE_DEPTH:
            return None
        if IDENTIFIER.fullmatch(text) is not None:
            if text not in assignments:
                return None
            return self._resolve(assignments, assignments[text], depth + 1)
        return text

    def _bracket_depth(self, text: str) -> int:
        code = ProgramText(text).code
        depth = 0
        for char in code:
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
        return max(0, depth)

    def _outer_brackets_wrap(self, text: str, opening: str, closing: str) -> bool:
        code = ProgramText(text).code
        depth = 0
        for index, char in enumerate(code):
            if char == opening:
                depth += 1
            elif char == closing:
                depth -= 1
                if depth == 0 and index != len(code) - 1:
                    return False
                if depth < 0:
                    return False
        return depth == 0


class PlanningReportCardExtractor:
    """Builds authoritative comparison facts from a submit source output."""

    def facts_for(
        self, source: SourceToolResult, source_id: str
    ) -> PlanningReportFacts | PresentationViolation:
        output = source.output
        if not isinstance(output, dict) or output.get("ok") is False:
            return self._not_published()
        data = output.get("data")
        body: dict[str, Any] = data if isinstance(data, dict) else output
        if body.get("ok", True) is not True or body.get("published") is not True:
            return self._not_published()
        card = body.get("artifact_card")
        if (
            not isinstance(card, dict)
            or card.get("artifact_type") != "experiment_planning_report"
            or not isinstance(card.get("payload"), dict)
        ):
            return PresentationViolation(
                rule="planning_report_source",
                code="PLANNING_REPORT_CARD_MISSING",
                message="来源提交记录未返回已发布的权威实验规划报告卡片，已回退原生卡片展示",
            )
        try:
            payload = ExperimentPlanningReportPayload.model_validate(card["payload"])
        except ValidationError:
            return PresentationViolation(
                rule="planning_report_source",
                code="PLANNING_REPORT_PAYLOAD_INVALID",
                message="权威实验规划报告正文结构不完整，无法核对展示内容，已回退原生卡片展示",
            )
        numbers: list[float] = list(payload.parameters.values())
        masks: list[str] = list(payload.parameters.keys())
        masks.extend([payload.goal, payload.model_rationale, payload.exploratory_notes])
        for metric in payload.quoted_metrics:
            numbers.append(float(metric.value))
            masks.extend(
                [metric.name, metric.metric_key, metric.run_id, metric.tool_call_id]
            )
            unit_number = self._numeric_unit(metric.unit)
            if unit_number is not None:
                numbers.append(unit_number)
            elif any(ch.isalpha() for ch in metric.unit):
                masks.append(metric.unit)
        for constraint in payload.objective_constraints:
            numbers.extend([float(constraint.target), float(constraint.tolerance)])
            masks.extend([constraint.name, constraint.metric_key])
        for section in payload.sections:
            masks.extend([section.key, section.title, section.content])
        for ref in payload.run_refs:
            masks.extend([ref.tool_call_id, ref.run_id, ref.purpose])
        masks.append(source_id)
        ordered_masks = sorted({item for item in masks if item}, key=len, reverse=True)
        return PlanningReportFacts(
            numbers=tuple(numbers), mask_strings=tuple(ordered_masks)
        )

    def _numeric_unit(self, unit: str) -> float | None:
        text = unit.strip()
        if NUMBER_TOKEN.fullmatch(text) is None:
            return None
        return float(text)

    def _not_published(self) -> PresentationViolation:
        return PresentationViolation(
            rule="planning_report_source",
            code="PLANNING_REPORT_NOT_PUBLISHED",
            message="来源提交未返回发布成功结论，不能生成实验规划报告正文界面",
        )


class PlanningReportSourceRule:
    """Hard-denies planning report bodies not provably faithful to one published submit.

    Runs inside PresentationGate source checks using only archived source results
    already read through SourceToolResultReader, so both classifier-disabled allow
    and human confirm/edit recheck enforce identical deterministic rules.
    """

    RULE = "planning_report_source"
    SUBMIT_TOOL = "submit_experiment_planning_report"
    REPORT_TOOLS = frozenset(
        {
            "submit_experiment_planning_report",
            "validate_experiment_planning_report",
            "search_experiment_planning_reports",
        }
    )
    NATIVE_PHRASES = (
        "核验结论",
        "核验通过",
        "核验未通过",
        "确定性核验",
        "已发布",
        "待确认",
        "待审核",
        "已确认",
        "确认产物",
        "驳回",
    )
    NATIVE_BUTTON_WORDS = ("确认", "驳回", "导出", "发布", "编辑", "核验")
    NUMBER_TOLERANCE = 1e-9

    def __init__(self) -> None:
        self._parser = PlanningReportProgramParser()
        self._extractor = PlanningReportCardExtractor()

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        results = context.presentation.source_results
        if not self._applies(descriptor, results):
            return None
        ids = list(descriptor.source_tool_call_ids)
        if (
            len(ids) != 1
            or len(set(ids)) != 1
            or len(results) != 1
            or results[0].tool_call_id != ids[0]
        ):
            return self._violation(
                "PLANNING_REPORT_SOURCE_COUNT_INVALID",
                "实验规划报告正文只能标注唯一一次提交的来源记录，已回退原生卡片展示",
            )
        source = results[0]
        failure = source.failure()
        if failure is not None:
            return self._violation(failure[0], failure[1])
        if source.tool_name != self.SUBMIT_TOOL:
            return self._violation(
                "PLANNING_REPORT_SOURCE_NOT_SUBMIT",
                "实验规划报告正文来源不是正式发布提交记录，已回退原生卡片展示",
            )
        facts = self._extractor.facts_for(source, ids[0])
        if isinstance(facts, PresentationViolation):
            return facts
        body = self._parser.extract_body(descriptor.program)
        if body is None:
            return self._violation(
                "PLANNING_REPORT_BODY_UNPROVABLE",
                "界面数据正文包含无法静态核对的表达式，不能证明与权威报告一致",
            )
        if not self._numbers_match(body.numbers, facts.numbers):
            return self._value_mismatch()
        for text in body.texts:
            masked = self._mask(text, facts.mask_strings)
            for token in STRING_NUMBER.findall(masked):
                if not self._numbers_match([float(token)], facts.numbers):
                    return self._value_mismatch()
        for text in (*body.texts, *body.plain_texts):
            masked = self._mask(text, facts.mask_strings)
            if any(phrase in masked for phrase in self.NATIVE_PHRASES):
                return self._native_violation()
        for label in body.buttons:
            if any(word in label for word in self.NATIVE_BUTTON_WORDS):
                return self._native_violation()
        return None

    def _applies(
        self, descriptor: InterfaceDescriptor, results: tuple[SourceToolResult, ...]
    ) -> bool:
        for result in results:
            if result.tool_name in self.REPORT_TOOLS or self._has_report_card(result.output):
                return True
        literals = ProgramText(descriptor.program).literals
        return any(
            "实验规划" in literal or "规划报告" in literal for literal in literals
        )

    def _has_report_card(self, output: Any) -> bool:
        if not isinstance(output, dict):
            return False
        candidates = [output]
        if isinstance(output.get("data"), dict):
            candidates.append(output["data"])
        for candidate in candidates:
            card = candidate.get("artifact_card")
            if isinstance(card, dict) and card.get("artifact_type") == "experiment_planning_report":
                return True
            items = candidate.get("items")
            if isinstance(items, list):
                for item in items:
                    if self._has_report_card(item):
                        return True
        return False

    def _numbers_match(
        self, values: list[float] | tuple[float, ...], allowed: tuple[float, ...]
    ) -> bool:
        return all(
            any(abs(value - target) <= self.NUMBER_TOLERANCE for target in allowed)
            for value in values
        )

    def _mask(self, text: str, masks: tuple[str, ...]) -> str:
        masked = text
        for item in masks:
            if item:
                masked = masked.replace(item, " ")
        return masked

    def _value_mismatch(self) -> PresentationViolation:
        return self._violation(
            "PLANNING_REPORT_VALUE_MISMATCH",
            "界面展示的数值或运行引用与权威实验规划报告不一致，已回退原生卡片展示",
        )

    def _native_violation(self) -> PresentationViolation:
        return self._violation(
            "PLANNING_REPORT_NATIVE_STATE_FORBIDDEN",
            "界面包含产物状态、核验结论或确认导出控件文案，这些内容仅由原生卡片呈现",
        )

    def _violation(self, code: str, message: str) -> PresentationViolation:
        return PresentationViolation(rule=self.RULE, code=code, message=message)


__all__ = ["PlanningReportSourceRule"]

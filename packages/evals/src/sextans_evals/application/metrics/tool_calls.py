from __future__ import annotations

from typing import Any

from runtime_app.skills.activation import BUILTIN_TOOL_NAMES

from sextans_evals.application.dataset.model import ExpectedToolCall
from sextans_evals.application.metrics.model import ToolCallScore
from sextans_evals.application.runner.model import CaseTrace, ToolCallTrace


class ToolCallAccuracyMetric:
    """Scores whether the agent selected the expected tools with correct arguments."""

    def score(self, trace: CaseTrace) -> ToolCallScore:
        expected = list(trace.case.expected_tool_calls)
        actual = [call for call in trace.tool_calls if call.tool_name not in BUILTIN_TOOL_NAMES]
        denominator = max(len(expected), len(actual))
        if denominator == 0:
            return ToolCallScore(selection_accuracy=1.0, argument_accuracy=1.0, accuracy=1.0)
        selection_hits = 0
        argument_hits = 0
        mismatches: list[str] = []
        for index in range(denominator):
            expected_call = expected[index] if index < len(expected) else None
            actual_call = actual[index] if index < len(actual) else None
            if expected_call is None:
                mismatches.append(f"#{index + 1}: unexpected extra call {actual_call.tool_name}")
                continue
            if actual_call is None:
                mismatches.append(f"#{index + 1}: missing call {expected_call.tool}")
                continue
            if actual_call.tool_name != expected_call.tool:
                mismatches.append(
                    f"#{index + 1}: expected {expected_call.tool}, got {actual_call.tool_name}"
                )
                continue
            selection_hits += 1
            if self._args_match(expected_call, actual_call):
                argument_hits += 1
            else:
                mismatches.append(f"#{index + 1}: arguments for {expected_call.tool} did not match")
        selection = selection_hits / denominator
        arguments = argument_hits / denominator
        return ToolCallScore(
            selection_accuracy=selection,
            argument_accuracy=arguments,
            accuracy=(selection_hits + argument_hits) / (2 * denominator),
            mismatches=tuple(mismatches),
        )

    def _args_match(self, expected: ExpectedToolCall, actual: ToolCallTrace) -> bool:
        for key, value in expected.args.items():
            if key not in actual.args or actual.args[key] != value:
                return False
        for key, terms in expected.arg_contains.items():
            if key not in actual.args:
                return False
            if not self._contains_all(actual.args[key], terms):
                return False
        return True

    def _contains_all(self, value: Any, terms: list[str]) -> bool:
        if isinstance(value, str):
            return all(term in value for term in terms)
        if isinstance(value, list):
            strings = [item for item in value if isinstance(item, str)]
            return all(any(term in item for item in strings) for term in terms)
        if isinstance(value, dict):
            rendered = " ".join(str(item) for item in value.values())
            return all(term in rendered for term in terms)
        return False

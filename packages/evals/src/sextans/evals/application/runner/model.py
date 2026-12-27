from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sextans.evals.application.dataset.model import EvalCase


@dataclass(frozen=True)
class ToolCallTrace:
    """One tool call observed in the agent run, including its review and result."""

    tool_name: str
    args: dict[str, Any]
    review_decision: str | None
    status: str | None
    output: dict[str, Any] | None


@dataclass(frozen=True)
class CitationTrace:
    """A citation identifier found in the answer, an artifact or the handoff draft."""

    identifier: str
    source: str


@dataclass(frozen=True)
class CaseTrace:
    """Everything observed from running one evaluation case through the agent graph."""

    case: EvalCase
    tool_calls: tuple[ToolCallTrace, ...]
    final_answer: str
    artifacts: tuple[dict[str, Any], ...]
    artifact_ids: tuple[str, ...]
    available_identifiers: frozenset[str]
    cited_identifiers: tuple[CitationTrace, ...]
    handoff: dict[str, Any] | None
    handoff_error: str | None
    run_error: str | None

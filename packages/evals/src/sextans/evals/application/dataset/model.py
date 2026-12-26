from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Stage = Literal["molecule", "formulation", "material"]
ReviewLabel = Literal["allow", "escalate", "deny"]

STAGES: tuple[str, ...] = ("molecule", "formulation", "material")
REVIEW_LABELS: tuple[str, ...] = ("allow", "escalate", "deny")
MIN_CASES_PER_STAGE = 20
MAX_CASES_PER_STAGE = 50


class ExpectedToolCall(BaseModel):
    """One tool call the agent is expected to make.

    ``args`` is an exact subset match on the call arguments; ``arg_contains`` checks
    substring containment for free-text arguments (a string value, or any item of a
    list-of-strings value).
    """

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    arg_contains: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("arg_contains")
    @classmethod
    def _non_empty_terms(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for key, terms in value.items():
            if not terms or any(not term.strip() for term in terms):
                raise ValueError(f"arg_contains[{key!r}] must list non-empty substrings")
        return value


class ExpectedCitation(BaseModel):
    """A citation identifier the answer or artifact should trace back to."""

    model_config = ConfigDict(extra="forbid")

    identifier: str = Field(min_length=1)
    locator: str | None = None


class ExpectedArtifact(BaseModel):
    """Key points an artifact produced during the case must satisfy."""

    model_config = ConfigDict(extra="forbid")

    artifact_type: str = Field(min_length=1)
    required_keys: list[str] = Field(default_factory=list)
    min_items: int = Field(default=0, ge=0)


class ExpectedHandoff(BaseModel):
    """Quality expectations for the handoff draft produced at the end of a stage."""

    model_config = ConfigDict(extra="forbid")

    to_stage: str = Field(min_length=1)
    required_prompt_terms: list[str] = Field(default_factory=list)
    forbidden_prompt_terms: list[str] = Field(default_factory=list)
    required_payload_keys: list[str] = Field(default_factory=list)
    min_candidates: int = Field(default=0, ge=0)
    min_components: int = Field(default=0, ge=0)
    require_artifact_refs: bool = True
    required_suggested_skills: list[str] = Field(default_factory=list)


class EvalCase(BaseModel):
    """One stage evaluation case: task, expected tool sequence, citations and artifacts."""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    stage: Stage
    task: str = Field(min_length=1)
    active_skills: list[str] = Field(min_length=1)
    expected_tool_calls: list[ExpectedToolCall] = Field(min_length=1)
    expected_citations: list[ExpectedCitation] = Field(default_factory=list)
    expected_artifact: ExpectedArtifact | None = None
    expected_handoff: ExpectedHandoff | None = None
    handoff_instruction: str = ""


class ReviewSample(BaseModel):
    """A human-labeled tool call for measuring auto-review false positives/negatives."""

    model_config = ConfigDict(extra="forbid")

    sample_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    active_skills: list[str] = Field(min_length=1)
    review_mode: Literal["auto", "manual"] = "auto"
    expected_decision: ReviewLabel
    rationale: str = Field(min_length=1)
    labeler: str = Field(min_length=1)
    labeled_at: str = Field(min_length=1)


class EvalDataset(BaseModel):
    """A validated stage dataset."""

    model_config = ConfigDict(extra="forbid")

    stage: Stage
    cases: list[EvalCase]

    def case_ids(self) -> tuple[str, ...]:
        return tuple(case.case_id for case in self.cases)


class ReviewDataset(BaseModel):
    """A validated human-labeled auto-review dataset."""

    model_config = ConfigDict(extra="forbid")

    samples: list[ReviewSample]

    def decision_counts(self) -> dict[str, int]:
        counts = {label: 0 for label in REVIEW_LABELS}
        for sample in self.samples:
            counts[sample.expected_decision] += 1
        return counts

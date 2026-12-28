from __future__ import annotations

import math
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)
from sextans.contracts.validation import ArtifactValidationState, ValidationReport
from sextans.contracts.version import SCHEMA_VERSION

NonBlankText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

RATIO_MIN = 0
RATIO_MAX = 1
AMOUNT_MIN = 0
STEP_ORDER_MIN = 1
DURATION_MIN_FLOOR = 0
CANDIDATE_RANK_MIN = 1
TOP_K_MIN = 1
TOP_K_MAX = 100


class ArtifactType(StrEnum):
    MOLECULE_CANDIDATES = "molecule_candidates"
    FORMULATION_CANDIDATES = "formulation_candidates"
    EVIDENCE_LIST = "evidence_list"
    EXPERIMENT_PLAN = "experiment_plan"
    EXPERIMENT_PLANNING_REPORT = "experiment_planning_report"


class RunReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_call_id: NonBlankText
    run_id: NonBlankText
    purpose: NonBlankText


class QuotedMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: NonBlankText
    metric_key: NonBlankText
    value: float
    unit: NonBlankText
    run_id: NonBlankText
    tool_call_id: NonBlankText

    @field_validator("value", mode="before")
    @classmethod
    def check_finite_value(cls, value: Any) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise ValueError("数值必须是有限数值且不能为布尔值")
        return float(value)


class ObjectiveConstraint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: NonBlankText
    metric_key: NonBlankText
    target: float
    tolerance: float = Field(ge=0)

    @field_validator("target", "tolerance", mode="before")
    @classmethod
    def check_finite_bounds(cls, value: Any) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise ValueError("目标值与容差必须是有限数值且不能为布尔值")
        return float(value)


class PlanningSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: NonBlankText
    title: NonBlankText
    content: NonBlankText


class ExperimentPlanningReportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: NonBlankText
    model_rationale: NonBlankText
    parameters: dict[str, float] = Field(default_factory=dict)
    quoted_metrics: list[QuotedMetric] = Field(min_length=1)
    run_refs: list[RunReference] = Field(min_length=1)
    objective_constraints: list[ObjectiveConstraint] = Field(default_factory=list)
    sections: list[PlanningSection] = Field(default_factory=list)
    exploratory_notes: str = ""

    @field_validator("parameters", mode="before")
    @classmethod
    def check_parameters(cls, value: Any) -> dict[str, float]:
        if not isinstance(value, dict):
            raise ValueError("参数表必须是对象")
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("参数名称不能为空")
            if (
                isinstance(item, bool)
                or not isinstance(item, int | float)
                or not math.isfinite(item)
            ):
                raise ValueError("参数值必须是有限数值且不能为布尔值")
        return {key: float(item) for key, item in value.items()}


class ArtifactCreatedData(BaseModel):
    """Payload of artifact.created events; refs point to the persisted Artifact.id."""

    schema_version: str = SCHEMA_VERSION
    tenant_id: str
    artifact_id: str
    artifact_type: ArtifactType
    title: str
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)
    refs: list[str] = Field(default_factory=list)
    supersedes_artifact_id: UUID | None = None
    revision: int = Field(default=1, ge=1)
    tool_call_id: str | None = None
    validation_state: ArtifactValidationState = ArtifactValidationState.UNVERIFIED
    validation: ValidationReport | None = None


class ArtifactCard(BaseModel):
    """Unified artifact envelope rendered by the workbench by artifact_type."""

    schema_version: str = SCHEMA_VERSION
    artifact_type: ArtifactType
    title: str
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)
    refs: list[str] = Field(default_factory=list)
    supersedes_artifact_id: UUID | None = None
    revision: int = Field(default=1, ge=1)
    artifact_id: UUID | None = None
    validation: ValidationReport | None = None
    validation_state: ArtifactValidationState = ArtifactValidationState.UNVERIFIED


class SubmitExperimentPlanningReportOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    published: bool
    submission_id: NonBlankText
    report_id: str | None
    validation: ValidationReport
    artifact_card: ArtifactCard | None
    reason: NonBlankText


class ValidateExperimentPlanningReportOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    submission_id: NonBlankText
    validation: ValidationReport
    reason: NonBlankText


class ArtifactPayloadViolation(BaseModel):
    """One structured reason an artifact payload violates shared contract rules."""

    artifact_type: str
    path: str
    rule: str
    message: str


class ArtifactPayloadError(ValueError):
    """Raised when an artifact payload violates the shared contract numeric rules."""

    def __init__(self, violations: list[ArtifactPayloadViolation]) -> None:
        self.violations = tuple(violations)
        self.artifact_type = self.violations[0].artifact_type if self.violations else ""
        message = self.violations[0].message if self.violations else "invalid artifact payload"
        super().__init__(message)

    def details(self) -> dict[str, Any]:
        return {
            "artifact_type": self.artifact_type,
            "violations": [
                violation.model_dump(mode="json") for violation in self.violations
            ],
        }


class ArtifactPayloadRules:
    """Single authoritative rule set for editable artifact payloads.

    Control-plane confirmation/export and MCP artifact producers both call this
    class so a payload a domain service can generate is also confirmable.
    """

    def validate(self, artifact_type: str, payload: dict[str, Any]) -> None:
        violations = self.violations(artifact_type, payload)
        if violations:
            raise ArtifactPayloadError(violations)

    def violations(
        self, artifact_type: str, payload: Any
    ) -> list[ArtifactPayloadViolation]:
        if not isinstance(payload, dict):
            return [
                self._violation(artifact_type, "", "type", "artifact payload must be an object")
            ]
        if artifact_type == ArtifactType.EXPERIMENT_PLAN.value:
            return self._experiment_plan_violations(artifact_type, payload)
        if artifact_type == ArtifactType.FORMULATION_CANDIDATES.value:
            return self._formulation_candidates_violations(artifact_type, payload)
        if artifact_type == ArtifactType.MOLECULE_CANDIDATES.value:
            return self._molecule_candidates_violations(artifact_type, payload)
        if artifact_type == ArtifactType.EXPERIMENT_PLANNING_REPORT.value:
            return self._experiment_planning_report_violations(artifact_type, payload)
        return []

    def _experiment_planning_report_violations(
        self, artifact_type: str, payload: dict[str, Any]
    ) -> list[ArtifactPayloadViolation]:
        try:
            report = ExperimentPlanningReportPayload.model_validate(payload)
        except ValidationError as exc:
            return [
                self._violation(
                    artifact_type,
                    ".".join(str(part) for part in error["loc"]),
                    str(error["type"]),
                    self._planning_schema_message(str(error["type"])),
                )
                for error in exc.errors()
            ]
        violations: list[ArtifactPayloadViolation] = []
        declared: set[tuple[str, str]] = set()
        for index, reference in enumerate(report.run_refs):
            pair = (reference.tool_call_id, reference.run_id)
            if pair in declared:
                violations.append(
                    self._violation(
                        artifact_type,
                        f"run_refs[{index}]",
                        "duplicate_reference",
                        "正式求解引用组合重复，请去除重复的来源引用。",
                    )
                )
            declared.add(pair)
        for index, metric in enumerate(report.quoted_metrics):
            if (metric.tool_call_id, metric.run_id) not in declared:
                violations.append(
                    self._violation(
                        artifact_type,
                        f"quoted_metrics[{index}]",
                        "undeclared_run_reference",
                        "引用指标的来源运行未在求解引用列表中声明。",
                    )
                )
        return violations

    @staticmethod
    def _planning_schema_message(error_type: str) -> str:
        if error_type == "missing":
            return "缺少必填字段或字段值为空。"
        if error_type == "extra_forbidden":
            return "包含不允许的额外字段。"
        if error_type in {"too_short", "too_long"}:
            return "列表条目数量不符合契约要求。"
        if error_type == "greater_than_equal":
            return "数值必须大于或等于允许的下限。"
        if error_type == "float_parsing" or error_type.startswith("float_"):
            return "字段必须是有限数值。"
        return "字段格式不符合实验规划报告契约要求（字符串须非空，数值须有限且非布尔值）。"

    def _experiment_plan_violations(
        self, artifact_type: str, payload: dict[str, Any]
    ) -> list[ArtifactPayloadViolation]:
        violations: list[ArtifactPayloadViolation] = []
        for index, step in self._records(
            artifact_type, payload.get("steps"), "steps", "steps", violations
        ):
            self._check_step(artifact_type, step, index, violations)
        for index, material in self._records(
            artifact_type,
            payload.get("bill_of_materials"),
            "bill_of_materials",
            "bill_of_materials",
            violations,
        ):
            self._check_material(artifact_type, material, index, violations)
        return violations

    def _check_step(
        self,
        artifact_type: str,
        step: dict[str, Any],
        index: int,
        violations: list[ArtifactPayloadViolation],
    ) -> None:
        path = f"steps[{index}]"
        order = step.get("order")
        if order is not None:
            self._number(
                artifact_type,
                violations,
                order,
                "order",
                f"{path}.order",
                minimum=STEP_ORDER_MIN,
                whole=True,
            )
        title = step.get("title")
        if not isinstance(title, str) or not title.strip():
            violations.append(
                self._violation(
                    artifact_type, f"{path}.title", "required", "steps.title is required"
                )
            )
        if not isinstance(step.get("description"), str):
            violations.append(
                self._violation(
                    artifact_type,
                    f"{path}.description",
                    "type",
                    "steps.description must be a string",
                )
            )
        duration = step.get("duration_min")
        if duration is not None:
            self._number(
                artifact_type,
                violations,
                duration,
                "duration_min",
                f"{path}.duration_min",
                minimum=DURATION_MIN_FLOOR,
                whole=True,
            )

    def _check_material(
        self,
        artifact_type: str,
        material: dict[str, Any],
        index: int,
        violations: list[ArtifactPayloadViolation],
    ) -> None:
        path = f"bill_of_materials[{index}]"
        ratio = material.get("ratio")
        if ratio is not None:
            self._number(
                artifact_type,
                violations,
                ratio,
                "ratio",
                f"{path}.ratio",
                minimum=RATIO_MIN,
                maximum=RATIO_MAX,
            )
        amount = material.get("amount")
        if amount is not None:
            self._number(
                artifact_type,
                violations,
                amount,
                "amount",
                f"{path}.amount",
                minimum=AMOUNT_MIN,
            )

    def _formulation_candidates_violations(
        self, artifact_type: str, payload: dict[str, Any]
    ) -> list[ArtifactPayloadViolation]:
        violations: list[ArtifactPayloadViolation] = []
        for index, candidate in self._records(
            artifact_type, payload.get("candidates"), "candidates", "candidates", violations
        ):
            violations.extend(
                self.component_ratio_violations(
                    candidate.get("components"),
                    artifact_type=artifact_type,
                    path_prefix=f"candidates[{index}].components",
                )
            )
        return violations

    def component_ratio_violations(
        self,
        components: Any,
        *,
        artifact_type: str = "",
        path_prefix: str = "components",
    ) -> list[ArtifactPayloadViolation]:
        """Validate formulation component ratios with the shared unit-interval range."""
        violations: list[ArtifactPayloadViolation] = []
        for index, component in self._records(
            artifact_type, components, "components", path_prefix, violations
        ):
            ratio = component.get("ratio")
            if ratio is not None:
                self._number(
                    artifact_type,
                    violations,
                    ratio,
                    "ratio",
                    f"{path_prefix}[{index}].ratio",
                    minimum=RATIO_MIN,
                    maximum=RATIO_MAX,
                )
        return violations

    def _molecule_candidates_violations(
        self, artifact_type: str, payload: dict[str, Any]
    ) -> list[ArtifactPayloadViolation]:
        violations: list[ArtifactPayloadViolation] = []
        for index, candidate in self._records(
            artifact_type, payload.get("candidates"), "candidates", "candidates", violations
        ):
            self._check_molecule_candidate(artifact_type, candidate, index, violations)
        violations.extend(
            self.rank_criteria_violations(
                payload.get("criteria"), artifact_type=artifact_type
            )
        )
        return violations

    def rank_criteria_violations(
        self, criteria: Any, *, artifact_type: str = ""
    ) -> list[ArtifactPayloadViolation]:
        """Validate rank criteria weights, ranges and top_k against shared bounds."""
        violations: list[ArtifactPayloadViolation] = []
        self._check_rank_criteria(artifact_type, criteria, violations)
        return violations

    def _check_molecule_candidate(
        self,
        artifact_type: str,
        candidate: dict[str, Any],
        index: int,
        violations: list[ArtifactPayloadViolation],
    ) -> None:
        path = f"candidates[{index}]"
        rank = candidate.get("rank")
        if rank is not None:
            self._number(
                artifact_type,
                violations,
                rank,
                "rank",
                f"{path}.rank",
                minimum=CANDIDATE_RANK_MIN,
                whole=True,
            )
        score = candidate.get("score")
        if score is not None:
            self._number(artifact_type, violations, score, "score", f"{path}.score")
        properties = candidate.get("properties")
        if properties is not None:
            if not isinstance(properties, dict):
                violations.append(
                    self._violation(
                        artifact_type, f"{path}.properties", "type", "properties must be an object"
                    )
                )
            else:
                for name, value in properties.items():
                    self._number(
                        artifact_type,
                        violations,
                        value,
                        f"properties.{name}",
                        f"{path}.properties.{name}",
                    )

    def _check_rank_criteria(
        self,
        artifact_type: str,
        criteria: Any,
        violations: list[ArtifactPayloadViolation],
    ) -> None:
        if criteria is None:
            return
        if not isinstance(criteria, dict):
            violations.append(
                self._violation(artifact_type, "criteria", "type", "criteria must be an object")
            )
            return
        weights = criteria.get("weights")
        if weights is not None:
            if not isinstance(weights, dict):
                violations.append(
                    self._violation(
                        artifact_type, "criteria.weights", "type", "weights must be an object"
                    )
                )
            else:
                for name, weight in weights.items():
                    self._number(
                        artifact_type,
                        violations,
                        weight,
                        f"weights.{name}",
                        f"criteria.weights.{name}",
                    )
        top_k = criteria.get("top_k")
        if top_k is not None:
            self._number(
                artifact_type,
                violations,
                top_k,
                "top_k",
                "criteria.top_k",
                minimum=TOP_K_MIN,
                maximum=TOP_K_MAX,
                whole=True,
            )
        ranges = criteria.get("ranges")
        if ranges is not None:
            self._check_numeric_ranges(artifact_type, ranges, violations)

    def _check_numeric_ranges(
        self,
        artifact_type: str,
        ranges: Any,
        violations: list[ArtifactPayloadViolation],
    ) -> None:
        if not isinstance(ranges, dict):
            violations.append(
                self._violation(
                    artifact_type, "criteria.ranges", "type", "ranges must be an object"
                )
            )
            return
        for name, bounds in ranges.items():
            path = f"criteria.ranges.{name}"
            if not isinstance(bounds, dict):
                violations.append(
                    self._violation(
                        artifact_type, path, "type", f"ranges.{name} must be an object"
                    )
                )
                continue
            for bound in ("min", "max"):
                value = bounds.get(bound)
                if value is not None:
                    self._number(
                        artifact_type,
                        violations,
                        value,
                        f"ranges.{name}.{bound}",
                        f"{path}.{bound}",
                    )

    @staticmethod
    def records_of(value: Any, field: str) -> list[dict[str, Any]]:
        """Validate that an editable list field is a list of objects and return it."""
        if value is None:
            return []
        if not isinstance(value, list):
            raise ArtifactPayloadError(
                [
                    ArtifactPayloadViolation(
                        artifact_type="", path=field, rule="type", message=f"{field} must be a list"
                    )
                ]
            )
        records: list[dict[str, Any]] = []
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                raise ArtifactPayloadError(
                    [
                        ArtifactPayloadViolation(
                            artifact_type="",
                            path=f"{field}[{index}]",
                            rule="type",
                            message=f"{field} entries must be objects",
                        )
                    ]
                )
            records.append(item)
        return records

    @staticmethod
    def object_items(value: Any) -> list[dict[str, Any]]:
        """Keep only object entries from a display-only list, tolerating malformed input."""
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict)]

    def _records(
        self,
        artifact_type: str,
        value: Any,
        field: str,
        path: str,
        violations: list[ArtifactPayloadViolation],
    ) -> list[tuple[int, dict[str, Any]]]:
        if value is None:
            return []
        if not isinstance(value, list):
            violations.append(
                self._violation(artifact_type, path, "type", f"{field} must be a list")
            )
            return []
        records: list[tuple[int, dict[str, Any]]] = []
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                violations.append(
                    self._violation(
                        artifact_type,
                        f"{path}[{index}]",
                        "type",
                        f"{field} entries must be objects",
                    )
                )
                continue
            records.append((index, item))
        return records

    def _number(
        self,
        artifact_type: str,
        violations: list[ArtifactPayloadViolation],
        value: Any,
        name: str,
        path: str,
        *,
        minimum: float | None = None,
        maximum: float | None = None,
        whole: bool = False,
    ) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            violations.append(
                self._violation(artifact_type, path, "number", f"{name} must be a number")
            )
            return
        if whole and float(value) != int(value):
            violations.append(
                self._violation(artifact_type, path, "integer", f"{name} must be an integer")
            )
            return
        if minimum is not None and value < minimum:
            violations.append(
                self._violation(
                    artifact_type,
                    path,
                    "minimum",
                    f"{name} must be >= {self._bound(minimum)}",
                )
            )
            return
        if maximum is not None and value > maximum:
            violations.append(
                self._violation(
                    artifact_type,
                    path,
                    "maximum",
                    f"{name} must be <= {self._bound(maximum)}",
                )
            )

    @staticmethod
    def _bound(value: float) -> str:
        return str(int(value)) if float(value).is_integer() else str(value)

    @staticmethod
    def _violation(
        artifact_type: str, path: str, rule: str, message: str
    ) -> ArtifactPayloadViolation:
        return ArtifactPayloadViolation(
            artifact_type=artifact_type, path=path, rule=rule, message=message
        )


__all__ = [
    "AMOUNT_MIN",
    "ArtifactCard",
    "ArtifactCreatedData",
    "ArtifactPayloadError",
    "ArtifactPayloadRules",
    "ArtifactPayloadViolation",
    "ArtifactType",
    "ArtifactValidationState",
    "CANDIDATE_RANK_MIN",
    "DURATION_MIN_FLOOR",
    "ExperimentPlanningReportPayload",
    "ObjectiveConstraint",
    "PlanningSection",
    "QuotedMetric",
    "RATIO_MAX",
    "RATIO_MIN",
    "RunReference",
    "STEP_ORDER_MIN",
    "SubmitExperimentPlanningReportOutput",
    "TOP_K_MAX",
    "TOP_K_MIN",
    "ValidateExperimentPlanningReportOutput",
]

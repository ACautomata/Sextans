from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sextans.contracts import (
    ArtifactCard,
    ArtifactPayloadRules,
    ArtifactType,
    FindSimilarFormulationsInput,
    FormulationCandidateRecord,
    FormulationCandidatesPayload,
    FormulationComponentInput,
    FormulationSpecQuery,
    FormulationValidationReport,
    MCPErrorCode,
    RuleSeverity,
    SimilarFormulationRecord,
    ValidateFormulationInput,
    ValidationFinding,
)

DEFAULT_CANDIDATE_NAME = "候选配方"
SELECTOR_KEYS = frozenset({"role", "name_contains", "name_contains_any", "name_in"})
NUMERIC_TOLERANCE = 1e-6


class InvalidFormulationQuery(ValueError):
    """Raised when tool input violates the formulation contract."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = MCPErrorCode.INVALID_INPUT
        self.details = details or {}


class InvalidRuleExpression(ValueError):
    """Raised when a stored rule expression cannot be interpreted deterministically."""


class ComponentRatioPolicy:
    """Rejects formulation component ratios outside the shared contract interval."""

    def require(self, components: Any) -> None:
        violations = ArtifactPayloadRules().component_ratio_violations(
            components, artifact_type=ArtifactType.FORMULATION_CANDIDATES.value
        )
        if violations:
            raise InvalidFormulationQuery(
                violations[0].message,
                details={
                    "violations": [
                        violation.model_dump(mode="json") for violation in violations
                    ]
                },
            )


@dataclass(frozen=True)
class RuleOutcome:
    passed: bool
    message: str
    applicable: bool = True


@dataclass(frozen=True)
class ComponentSelector:
    """Matches formulation components by functional role and/or name fragments."""

    role: str | None = None
    name_contains: str | None = None
    name_contains_any: tuple[str, ...] = ()
    name_in: tuple[str, ...] = ()

    @classmethod
    def from_expression(cls, raw: Any) -> ComponentSelector:
        if not isinstance(raw, Mapping):
            raise InvalidRuleExpression("selector 必须是对象")
        unknown = set(raw) - SELECTOR_KEYS
        if unknown:
            raise InvalidRuleExpression(f"selector 包含未知字段：{sorted(unknown)}")
        role = cls._optional_text(raw.get("role"), "role")
        name_contains = cls._optional_text(raw.get("name_contains"), "name_contains")
        name_contains_any = cls._text_tuple(raw.get("name_contains_any"), "name_contains_any")
        name_in = cls._text_tuple(raw.get("name_in"), "name_in")
        selector = cls(
            role=role,
            name_contains=name_contains,
            name_contains_any=name_contains_any,
            name_in=name_in,
        )
        if not selector.has_criteria:
            raise InvalidRuleExpression("selector 至少需要一个匹配条件")
        return selector

    @staticmethod
    def _optional_text(value: Any, field: str) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise InvalidRuleExpression(f"selector.{field} 必须是非空字符串")
        return value.strip()

    @staticmethod
    def _text_tuple(value: Any, field: str) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, list) or not value:
            raise InvalidRuleExpression(f"selector.{field} 必须是非空列表")
        if not all(isinstance(item, str) and item.strip() for item in value):
            raise InvalidRuleExpression(f"selector.{field} 的每一项必须是非空字符串")
        return tuple(item.strip() for item in value)

    @property
    def has_criteria(self) -> bool:
        return bool(self.role or self.name_contains or self.name_contains_any or self.name_in)

    def matches(self, component: FormulationComponentInput) -> bool:
        if self.role is not None and component.role.strip().casefold() != self.role.casefold():
            return False
        name = component.name.strip().casefold()
        if self.name_contains is not None and self.name_contains.casefold() not in name:
            return False
        if self.name_contains_any and not any(
            token.casefold() in name for token in self.name_contains_any
        ):
            return False
        return not (self.name_in and name not in {item.casefold() for item in self.name_in})

    def matched(
        self, components: Sequence[FormulationComponentInput]
    ) -> list[FormulationComponentInput]:
        return [component for component in components if self.matches(component)]

    def label(self) -> str:
        if self.role:
            return self.role
        if self.name_contains:
            return self.name_contains
        if self.name_contains_any:
            return "、".join(self.name_contains_any)
        return "、".join(self.name_in)


class RuleExpression(ABC):
    """A declarative rule expression that evaluates deterministically against a formulation."""

    @abstractmethod
    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome: ...


class RatioSumRule(RuleExpression):
    def __init__(self, minimum: float, maximum: float) -> None:
        self._minimum = minimum
        self._maximum = maximum

    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome:
        total = sum(component.ratio for component in components)
        if self._minimum - NUMERIC_TOLERANCE <= total <= self._maximum + NUMERIC_TOLERANCE:
            return RuleOutcome(True, f"配比之和为 {total:.2f}，符合要求")
        return RuleOutcome(
            False,
            f"配比之和为 {total:.2f}，应在 {self._minimum:.2f}–{self._maximum:.2f} 之间",
        )


class ComponentLimitRule(RuleExpression):
    def __init__(self, selector: ComponentSelector, maximum: float) -> None:
        self._selector = selector
        self._maximum = maximum

    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome:
        over = [
            component
            for component in self._selector.matched(components)
            if component.ratio > self._maximum + NUMERIC_TOLERANCE
        ]
        if over:
            detail = "、".join(f"{item.name}（{item.ratio:.2f}）" for item in over)
            return RuleOutcome(
                False, f"{detail} 配比超过上限 {self._maximum:.2f}"
            )
        return RuleOutcome(True, f"{self._selector.label()} 配比均不超过 {self._maximum:.2f}")


class ComponentRatioRule(RuleExpression):
    def __init__(self, selector: ComponentSelector, minimum: float, maximum: float) -> None:
        self._selector = selector
        self._minimum = minimum
        self._maximum = maximum

    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome:
        total = sum(component.ratio for component in self._selector.matched(components))
        if self._minimum - NUMERIC_TOLERANCE <= total <= self._maximum + NUMERIC_TOLERANCE:
            return RuleOutcome(True, f"{self._selector.label()} 总配比 {total:.2f} 符合要求")
        return RuleOutcome(
            False,
            f"{self._selector.label()} 总配比 {total:.2f} 超出范围 "
            f"{self._minimum:.2f}–{self._maximum:.2f}",
        )


class ComponentPresenceRule(RuleExpression):
    def __init__(
        self, selector: ComponentSelector, minimum: int, maximum: int | None
    ) -> None:
        self._selector = selector
        self._minimum = minimum
        self._maximum = maximum

    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome:
        count = len(self._selector.matched(components))
        if count < self._minimum:
            return RuleOutcome(
                False,
                f"至少需要 {self._minimum} 个 {self._selector.label()}，当前 {count} 个",
            )
        if self._maximum is not None and count > self._maximum:
            return RuleOutcome(
                False,
                f"最多允许 {self._maximum} 个 {self._selector.label()}，当前 {count} 个",
            )
        return RuleOutcome(True, f"{self._selector.label()} 数量 {count} 符合要求")


class ForbiddenComponentRule(RuleExpression):
    def __init__(self, selector: ComponentSelector) -> None:
        self._selector = selector

    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome:
        found = self._selector.matched(components)
        if found:
            names = "、".join(component.name for component in found)
            return RuleOutcome(False, f"检出禁用物质：{names}")
        return RuleOutcome(True, "未检出禁用物质")


class ProcessParamRangeRule(RuleExpression):
    def __init__(
        self,
        param: str,
        minimum: float | None,
        maximum: float | None,
        required: bool,
    ) -> None:
        self._param = param
        self._minimum = minimum
        self._maximum = maximum
        self._required = required

    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome:
        if self._param not in process_params or process_params[self._param] is None:
            if self._required:
                return RuleOutcome(
                    False, f"缺少必需的工艺参数 {self._param}，无法判定", applicable=False
                )
            return RuleOutcome(
                True, f"未提供工艺参数 {self._param}，规则不适用且无法判定", applicable=False
            )
        value = process_params[self._param]
        if isinstance(value, bool) or not isinstance(value, int | float):
            return RuleOutcome(False, f"工艺参数 {self._param} 不是数值")
        numeric = float(value)
        if self._minimum is not None and numeric < self._minimum - NUMERIC_TOLERANCE:
            return RuleOutcome(
                False,
                f"工艺参数 {self._param} 为 {numeric:g}，低于下限 {self._minimum:g}",
            )
        if self._maximum is not None and numeric > self._maximum + NUMERIC_TOLERANCE:
            return RuleOutcome(
                False,
                f"工艺参数 {self._param} 为 {numeric:g}，高于上限 {self._maximum:g}",
            )
        return RuleOutcome(True, f"工艺参数 {self._param} 为 {numeric:g}，符合要求")


class IncompatiblePairRule(RuleExpression):
    def __init__(self, left: ComponentSelector, right: ComponentSelector) -> None:
        self._left = left
        self._right = right

    def evaluate(
        self, components: Sequence[FormulationComponentInput], process_params: Mapping[str, Any]
    ) -> RuleOutcome:
        left = self._left.matched(components)
        right = self._right.matched(components)
        if left and right:
            left_names = "、".join(component.name for component in left)
            right_names = "、".join(component.name for component in right)
            return RuleOutcome(
                False, f"「{left_names}」与「{right_names}」同时存在，需关注相容性"
            )
        return RuleOutcome(True, "未同时检出不相容组分")


class RuleExpressionParser:
    """Parses stored rule expression JSON into a deterministic evaluator."""

    def parse(self, raw: Any) -> RuleExpression:
        if not isinstance(raw, Mapping):
            raise InvalidRuleExpression("规则表达式必须是对象")
        kind = raw.get("type")
        if kind == "ratio_sum":
            minimum = self._number(raw, "min")
            maximum = self._number(raw, "max")
            if minimum > maximum:
                raise InvalidRuleExpression("ratio_sum 的 min 不能大于 max")
            return RatioSumRule(minimum, maximum)
        if kind == "component_limit":
            return ComponentLimitRule(
                ComponentSelector.from_expression(raw.get("selector")),
                self._non_negative(raw, "max"),
            )
        if kind == "component_ratio":
            minimum = self._optional_number(raw, "min") or 0.0
            maximum = self._non_negative(raw, "max")
            if minimum > maximum:
                raise InvalidRuleExpression("component_ratio 的 min 不能大于 max")
            return ComponentRatioRule(
                ComponentSelector.from_expression(raw.get("selector")), minimum, maximum
            )
        if kind == "component_presence":
            if raw.get("min_count") is None and raw.get("max_count") is None:
                raise InvalidRuleExpression("component_presence 需要 min_count 或 max_count")
            minimum = self._count(raw, "min_count", default=0)
            maximum = self._optional_count(raw, "max_count")
            if maximum is not None and minimum > maximum:
                raise InvalidRuleExpression("min_count 不能大于 max_count")
            return ComponentPresenceRule(
                ComponentSelector.from_expression(raw.get("selector")), minimum, maximum
            )
        if kind == "forbidden_component":
            return ForbiddenComponentRule(ComponentSelector.from_expression(raw.get("selector")))
        if kind == "process_param_range":
            minimum = self._optional_number(raw, "min")
            maximum = self._optional_number(raw, "max")
            if minimum is None and maximum is None:
                raise InvalidRuleExpression("process_param_range 需要 min 或 max")
            if minimum is not None and maximum is not None and minimum > maximum:
                raise InvalidRuleExpression("process_param_range 的 min 不能大于 max")
            return ProcessParamRangeRule(
                self._param(raw), minimum, maximum, bool(raw.get("required", False))
            )
        if kind == "incompatible_pair":
            return IncompatiblePairRule(
                ComponentSelector.from_expression(raw.get("left")),
                ComponentSelector.from_expression(raw.get("right")),
            )
        raise InvalidRuleExpression(f"未知的规则类型：{kind}")

    def _number(self, raw: Mapping[str, Any], key: str) -> float:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise InvalidRuleExpression(f"规则字段 {key} 必须是数值")
        return float(value)

    def _optional_number(self, raw: Mapping[str, Any], key: str) -> float | None:
        if raw.get(key) is None:
            return None
        return self._number(raw, key)

    def _non_negative(self, raw: Mapping[str, Any], key: str) -> float:
        value = self._number(raw, key)
        if value < 0:
            raise InvalidRuleExpression(f"规则字段 {key} 不能为负数")
        return value

    def _count(self, raw: Mapping[str, Any], key: str, default: int) -> int:
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidRuleExpression(f"规则字段 {key} 必须是非负整数")
        return value

    def _optional_count(self, raw: Mapping[str, Any], key: str) -> int | None:
        if raw.get(key) is None:
            return None
        return self._count(raw, key, 0)

    def _param(self, raw: Mapping[str, Any]) -> str:
        value = raw.get("param")
        if not isinstance(value, str) or not value.strip():
            raise InvalidRuleExpression("规则字段 param 必须是非空字符串")
        return value.strip()


RuleExpressionFactory = RuleExpressionParser()


@dataclass(frozen=True)
class FormulationRule:
    """A tenant-scoped formulation rule; owns its evaluation semantics."""

    id: UUID
    tenant_id: UUID
    rule_key: str
    description: str
    expression: dict[str, Any]
    severity: RuleSeverity
    active: bool
    created_at: datetime | None = None

    @property
    def category(self) -> str:
        return self.rule_key.split(".", 1)[0]

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> FormulationRule:
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            rule_key=row["rule_key"],
            description=row["description"],
            expression=dict(row["expression"] or {}),
            severity=RuleSeverity(row["severity"]),
            active=bool(row["active"]),
            created_at=row["created_at"],
        )

    def evaluate_outcome(
        self,
        components: Sequence[FormulationComponentInput],
        process_params: Mapping[str, Any],
    ) -> RuleOutcome:
        return RuleExpressionFactory.parse(self.expression).evaluate(components, process_params)

    def finding(self, outcome: RuleOutcome) -> ValidationFinding:
        return ValidationFinding(
            rule_key=self.rule_key,
            description=self.description,
            category=self.category,
            severity=self.severity,
            passed=outcome.passed,
            message=outcome.message,
        )

    def evaluate(
        self,
        components: Sequence[FormulationComponentInput],
        process_params: Mapping[str, Any],
    ) -> ValidationFinding:
        return self.finding(self.evaluate_outcome(components, process_params))


@dataclass(frozen=True)
class FormulationValidation:
    """Aggregated rule findings; only failed error-severity rules fail the formulation."""

    findings: tuple[ValidationFinding, ...]
    indeterminate: bool = False

    @property
    def passed(self) -> bool:
        return not self.indeterminate and self.errors == 0

    @property
    def errors(self) -> int:
        return sum(
            1
            for finding in self.findings
            if not finding.passed and finding.severity is RuleSeverity.ERROR
        )

    @property
    def warnings(self) -> int:
        return sum(
            1
            for finding in self.findings
            if not finding.passed and finding.severity is RuleSeverity.WARNING
        )

    def failed_findings(self) -> list[ValidationFinding]:
        return [finding for finding in self.findings if not finding.passed]

    def to_report(self) -> FormulationValidationReport:
        return FormulationValidationReport(
            passed=self.passed,
            rules_checked=len(self.findings),
            errors=self.errors,
            warnings=self.warnings,
            findings=list(self.findings),
        )


@dataclass(frozen=True)
class ValidateFormulationRequest:
    """Validated validate_formulation input."""

    components: tuple[FormulationComponentInput, ...]
    process_params: dict[str, Any]
    name: str | None

    def __post_init__(self) -> None:
        if self.name is not None and not self.name.strip():
            raise InvalidFormulationQuery("配方名称不能为空")

    @classmethod
    def from_request(
        cls, components: Any, process_params: Any = None, name: Any = None
    ) -> ValidateFormulationRequest:
        ComponentRatioPolicy().require(components)
        payload: dict[str, Any] = {"components": components}
        if process_params is not None:
            payload["process_params"] = process_params
        if name is not None:
            payload["name"] = name
        try:
            parsed = ValidateFormulationInput.model_validate(payload)
        except ValidationError as exc:
            raise InvalidFormulationQuery(cls._describe(exc)) from exc
        stripped_name = parsed.name.strip() if parsed.name is not None else None
        return cls(
            components=tuple(parsed.components),
            process_params=dict(parsed.process_params),
            name=stripped_name,
        )

    @staticmethod
    def _describe(exc: ValidationError) -> str:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first.get("loc", ())) or "参数"
        return f"配方参数不符合要求：{location} {first.get('msg', '')}".strip()


@dataclass(frozen=True)
class FormulationSpec:
    """Validated spec used to find similar historical formulations."""

    components: tuple[FormulationComponentInput, ...] = ()
    process_params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_request(cls, spec: Any) -> FormulationSpec:
        if isinstance(spec, Mapping):
            ComponentRatioPolicy().require(spec.get("components"))
        try:
            parsed = FindSimilarFormulationsInput.model_validate({"spec": spec})
        except ValidationError as exc:
            raise InvalidFormulationQuery(cls._describe(exc)) from exc
        return cls(
            components=tuple(parsed.spec.components),
            process_params=dict(parsed.spec.process_params),
        )

    @staticmethod
    def _describe(exc: ValidationError) -> str:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first.get("loc", ())) or "spec"
        return f"配方规格不符合要求：{location} {first.get('msg', '')}".strip()

    def to_query(self) -> FormulationSpecQuery:
        return FormulationSpecQuery(
            components=list(self.components), process_params=dict(self.process_params)
        )


@dataclass(frozen=True)
class FormulationCandidate:
    """A candidate formulation that can produce a formulation_candidates artifact card."""

    name: str
    components: tuple[FormulationComponentInput, ...]
    process_params: dict[str, Any]
    validation: FormulationValidation
    rationale: str = ""

    def to_record(self) -> FormulationCandidateRecord:
        return FormulationCandidateRecord(
            name=self.name,
            components=list(self.components),
            process_params=dict(self.process_params),
            validation_report=self.validation.to_report(),
            rationale=self.rationale,
        )

    def summary(self) -> str:
        report = self.validation.to_report()
        if report.rules_checked == 0 and not self.validation.indeterminate:
            return f"{self.name} 未配置启用的规则，未执行校验"
        if self.validation.indeterminate:
            return f"{self.name} 存在无法判定或不适用规则，未通过核验"
        if report.passed:
            text = f"{self.name} 通过 {report.rules_checked} 条规则校验"
            if report.warnings:
                text += f"，含 {report.warnings} 条提示"
            return text
        failed = self.validation.failed_findings()
        keys = "、".join(finding.rule_key for finding in failed)
        return f"{self.name} 未通过规则校验：{report.errors} 条硬约束未满足（{keys}）"

    def to_artifact_card(self) -> ArtifactCard | None:
        if not self.validation.passed:
            return None
        title = (
            f"候选配方：{self.name}"
            if self.name != DEFAULT_CANDIDATE_NAME
            else "候选配方（1 个）"
        )
        payload = FormulationCandidatesPayload(candidates=[self.to_record()])
        return ArtifactCard(
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            title=title,
            summary=self.summary(),
            payload=payload.model_dump(mode="json"),
        )


@dataclass(frozen=True)
class FormulationSimilarity:
    score: float
    reason: str


@dataclass(frozen=True)
class Formulation:
    """A historical formulation; owns deterministic similarity scoring."""

    id: UUID
    tenant_id: UUID
    name: str
    components: tuple[FormulationComponentInput, ...]
    spec: dict[str, Any]
    source: str | None = None
    created_at: datetime | None = None

    @property
    def process_params(self) -> dict[str, Any]:
        params = self.spec.get("process_params")
        return dict(params) if isinstance(params, Mapping) else {}

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Formulation:
        components = tuple(
            FormulationComponentInput.model_validate(item)
            for item in (row["components"] or [])
        )
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            components=components,
            spec=dict(row["spec"] or {}),
            source=row["source"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _values_equal(left: Any, right: Any) -> bool:
        numeric = (int, float)
        if (
            isinstance(left, numeric)
            and not isinstance(left, bool)
            and isinstance(right, numeric)
            and not isinstance(right, bool)
        ):
            return abs(float(left) - float(right)) < NUMERIC_TOLERANCE
        return left == right

    def similarity_to(self, spec: FormulationSpec) -> FormulationSimilarity:
        query_names = {component.name.strip().casefold() for component in spec.components}
        own_names = {component.name.strip().casefold() for component in self.components}
        shared = query_names & own_names
        component_score: float | None = None
        if query_names:
            union = query_names | own_names
            component_score = len(shared) / len(union) if union else 0.0
        matched_params: list[str] = []
        process_score: float | None = None
        if spec.process_params:
            own_params = self.process_params
            matched_params = [
                key
                for key, value in spec.process_params.items()
                if key in own_params and self._values_equal(value, own_params[key])
            ]
            process_score = len(matched_params) / len(spec.process_params)
        if component_score is not None and process_score is not None:
            score = 0.7 * component_score + 0.3 * process_score
        elif component_score is not None:
            score = component_score
        elif process_score is not None:
            score = process_score
        else:
            score = 0.0
        score = round(score, 4)
        return FormulationSimilarity(
            score=score, reason=self._match_reason(shared, matched_params, score)
        )

    def _match_reason(
        self, shared: set[str], matched_params: list[str], score: float
    ) -> str:
        if score <= 0:
            return "无相似之处"
        parts: list[str] = []
        if shared:
            display = [
                component.name
                for component in self.components
                if component.name.strip().casefold() in shared
            ]
            parts.append(f"共享 {len(shared)} 个组分（{'、'.join(display)}）")
        if matched_params:
            parts.append(f"工艺参数 {'、'.join(matched_params)} 一致")
        return "；".join(parts) if parts else "无相似之处"

    def to_record(self, similarity: FormulationSimilarity) -> SimilarFormulationRecord:
        return SimilarFormulationRecord(
            formulation_id=str(self.id),
            name=self.name,
            components=list(self.components),
            process_params=self.process_params,
            source=self.source,
            similarity=similarity.score,
            match_reason=similarity.reason,
        )

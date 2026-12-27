from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import (
    ArtifactCard,
    ArtifactPayloadRules,
    ArtifactType,
    ArtifactValidationState,
    ValidationIssue,
    ValidationReport,
    ValidationScope,
    ValidationStatus,
)

from formulation.application.formulation.model import (
    DEFAULT_CANDIDATE_NAME,
    FormulationCandidate,
    FormulationValidation,
    ValidateFormulationRequest,
)

RULE_IMPLEMENTATION_VERSION = "formulation-rules.evaluator-v1"


class PublicationConflict(ValueError):
    """One idempotency key cannot be reused for another proposal."""


@dataclass(frozen=True)
class Publication:
    operation_id: str
    report: ValidationReport
    card: ArtifactCard | None


class FormulationPublication:
    """Pure domain decision; persistence commits the complete outcome atomically."""

    def evaluate(
        self,
        tenant_id: UUID,
        operation_id: str,
        request: ValidateFormulationRequest,
        rules: list,
        artifact_id: UUID | None = None,
        publish: bool = True,
    ) -> Publication:
        proposal = {
            "components": [item.model_dump(mode="json") for item in request.components],
            "process_params": request.process_params,
            "name": request.name or DEFAULT_CANDIDATE_NAME,
        }
        outcomes = [
            (rule, rule.evaluate_outcome(request.components, request.process_params))
            for rule in rules
        ]
        applicable = [(rule, outcome) for rule, outcome in outcomes if outcome.applicable]
        findings = tuple(rule.finding(outcome) for rule, outcome in applicable)
        validation = FormulationValidation(
            findings,
            indeterminate=not rules or len(applicable) != len(outcomes),
        )
        violations = [
            ValidationIssue(
                code="hard_constraint_failed",
                kind="violation",
                message=finding.message,
                input_ref=self._input_ref(finding.rule_key, proposal),
                rule_key=finding.rule_key,
                details={"category": finding.category, "severity": finding.severity.value},
            )
            for finding in findings
            if not finding.passed and finding.severity.value == "error"
        ]
        warnings = [
            ValidationIssue(
                code="advisory_rule_failed",
                kind="warning",
                message=finding.message,
                input_ref=self._input_ref(finding.rule_key, proposal),
                rule_key=finding.rule_key,
                details={"category": finding.category},
            )
            for finding in findings
            if not finding.passed and finding.severity.value == "warning"
        ]
        indeterminate: list[ValidationIssue] = []
        if not rules:
            indeterminate.append(
                ValidationIssue(
                    code="no_applicable_rules",
                    kind="indeterminate",
                    message="当前租户没有启用的配方规则，无法判定",
                    input_ref="components",
                )
            )
        for rule, outcome in outcomes:
            if outcome.applicable:
                continue
            indeterminate.append(
                ValidationIssue(
                    code=(
                        "required_input_missing"
                        if not outcome.passed
                        else "rule_not_applicable"
                    ),
                    kind="indeterminate",
                    message=outcome.message,
                    input_ref="process_params",
                    rule_key=rule.rule_key,
                    details={
                        "category": rule.category,
                        "severity": rule.severity.value,
                    },
                )
            )
        if rules and not applicable:
            indeterminate.append(
                ValidationIssue(
                    code="no_applicable_rules",
                    kind="indeterminate",
                    message="当前输入没有可适用的配方规则，无法判定",
                    input_ref="process_params",
                )
            )
        status = self._status(violations, indeterminate, warnings)
        report = ValidationReport(
            validation_id=str(Uuid7.new()),
            domain="formulation_candidates",
            status=status,
            scope=ValidationScope(
                domain="配方与工艺参数",
                covered=[rule.rule_key for rule, _outcome in applicable],
                limitations=[
                    "通过仅表示通过当前编码规则，不证明可合成、绝对安全、实验成功或科学覆盖完整",
                    "未编码的相容性、安全和工艺条件不在通过范围内",
                ],
                required_inputs=["components.name", "components.ratio"],
            ),
            input=proposal,
            input_hash=ValidationReport.canonical_hash(proposal),
            rule_set_version=ValidationReport.canonical_hash(
                [
                    {
                        "key": rule.rule_key,
                        "expression": rule.expression,
                        "severity": rule.severity.value,
                    }
                    for rule in rules
                ]
            ),
            implementation_version=RULE_IMPLEMENTATION_VERSION,
            findings=[finding.model_dump(mode="json") for finding in findings],
            violations=violations,
            warnings=warnings,
            indeterminate=indeterminate,
        )
        if not publish:
            return Publication(operation_id=operation_id, report=report, card=None)
        if report.passed:
            artifact_id = artifact_id or Uuid7.new()
            card = self._card(request, validation, report, artifact_id)
            report = report.bind_artifact(artifact_id, card.payload)
            card = card.model_copy(update={"validation": report})
        else:
            card = self._exploration_card(report)
        ArtifactPayloadRules().validate(ArtifactType.FORMULATION_CANDIDATES.value, card.payload)
        return Publication(operation_id=operation_id, report=report, card=card)

    @staticmethod
    def _exploration_card(report: ValidationReport) -> ArtifactCard:
        return ArtifactCard(
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            title=f"探索记录：{report.status.value}",
            summary="仅供修正，不是已核验候选；不能确认为正式候选",
            payload=report.input,
            validation=report,
            validation_state=report.artifact_state,
        )

    @staticmethod
    def _card(request, validation, report, artifact_id: UUID | None) -> ArtifactCard:
        candidate = FormulationCandidate(
            name=request.name or DEFAULT_CANDIDATE_NAME,
            components=request.components,
            process_params=request.process_params,
            validation=validation,
        )
        title = (
            f"候选配方：{candidate.name}"
            if candidate.name != DEFAULT_CANDIDATE_NAME
            else "候选配方（1 个）"
        )
        payload = {"candidates": [candidate.to_record().model_dump(mode="json")]}
        return ArtifactCard(
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            artifact_id=artifact_id,
            title=title,
            summary=candidate.summary(),
            payload=payload,
            validation=report,
            validation_state=ArtifactValidationState.VERIFIED,
        )

    @staticmethod
    def _status(violations, indeterminate, warnings) -> ValidationStatus:
        if violations:
            return ValidationStatus.FAILED
        if indeterminate:
            return ValidationStatus.INDETERMINATE
        if warnings:
            return ValidationStatus.PASSED_WITH_WARNINGS
        return ValidationStatus.PASSED

    @staticmethod
    def _input_ref(rule_key: str, proposal: dict[str, Any]) -> str:
        if rule_key.startswith("ratio."):
            return "components[*].ratio"
        if rule_key.startswith("safety.water") or "process" in rule_key:
            return "process_params"
        return "components"

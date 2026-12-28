from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import (
    ArtifactCard,
    ArtifactPayloadRules,
    ArtifactType,
    ArtifactValidationState,
    ExperimentPlanningReportPayload,
    SubmitExperimentPlanningReportOutput,
    ValidateExperimentPlanningReportOutput,
    ValidationIssue,
    ValidationReport,
    ValidationScope,
    ValidationStatus,
)


class PlanningInputError(ValueError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


class PlanningIdentityError(PlanningInputError):
    pass


class PlanningForbiddenError(PermissionError):
    pass


@dataclass(frozen=True)
class PlanningActor:
    tenant_id: str
    user_id: str
    session_id: str | None = None
    role: str = ""
    actor_kind: str = "main_assistant"
    actor_id: str = "main"

    def ensure_publisher(self) -> None:
        if self.role == "viewer":
            raise PlanningForbiddenError("只读角色不能提交实验规划报告")

    def require_tenant(self) -> str:
        if not self.tenant_id or not str(self.tenant_id).strip():
            raise PlanningIdentityError("缺少有效的租户身份信息")
        return str(self.tenant_id)

    def require_session(self) -> str:
        if not self.session_id or not str(self.session_id).strip():
            raise PlanningIdentityError("缺少会话身份信息，无法核验当前会话的正式求解记录")
        return str(self.session_id)


@dataclass(frozen=True)
class PlanVerificationContext:
    tenant_id: str
    session_id: str
    validation_id: str


@dataclass(frozen=True)
class RunLogRecord:
    tool_call_id: str
    tenant_id: str
    session_id: str
    tool_name: str
    mcp_server: str
    status: str
    review_result: str | None = None
    input: dict[str, Any] | None = None
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    created_at: str | None = None

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> RunLogRecord:
        created = row.get("created_at")
        if isinstance(created, datetime):
            created_at = created.isoformat()
        elif created is None:
            created_at = None
        else:
            created_at = str(created)
        input_value = row.get("input")
        output_value = row.get("output")
        error_value = row.get("error")
        review = row.get("review_result")
        return cls(
            tool_call_id=str(row.get("tool_call_id") or ""),
            tenant_id=str(row.get("tenant_id") or ""),
            session_id=str(row.get("session_id") or ""),
            tool_name=str(row.get("tool_name") or ""),
            mcp_server=str(row.get("mcp_server") or ""),
            status=str(row.get("status") or ""),
            review_result=None if review is None else str(review),
            input=dict(input_value) if isinstance(input_value, Mapping) else None,
            output=dict(output_value) if isinstance(output_value, Mapping) else None,
            error=dict(error_value) if isinstance(error_value, Mapping) else None,
            created_at=created_at,
        )

    def snapshot(self) -> dict[str, Any]:
        output = self.output if isinstance(self.output, dict) else {}
        input_data = self.input if isinstance(self.input, dict) else {}
        return {
            "tool_call_id": self.tool_call_id,
            "session_id": self.session_id,
            "tenant_id": self.tenant_id,
            "tool_name": self.tool_name,
            "mcp_server": self.mcp_server,
            "status": self.status,
            "review_result": self.review_result,
            "input_sha256": self._digest(input_data),
            "output_sha256": self._digest(output),
            "run_id": output.get("run_id"),
            "run_status": output.get("run_status"),
            "params": output.get("params") if isinstance(output.get("params"), dict) else None,
            "metrics": (output.get("metrics") if isinstance(output.get("metrics"), dict) else None),
            "created_at": self.created_at,
        }

    @staticmethod
    def _digest(value: dict[str, Any]) -> str:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            default=str,
        ).encode()
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@dataclass(frozen=True)
class ReferenceGateResult:
    tool_call_id: str
    run_id: str
    record: RunLogRecord | None
    violation: ValidationIssue | None = None
    indeterminate: ValidationIssue | None = None
    warnings: tuple[ValidationIssue, ...] = ()
    actual_params: dict[str, Any] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return self.record is not None and self.violation is None and self.indeterminate is None


@dataclass(frozen=True)
class ReferenceGateSummary:
    results: list[ReferenceGateResult]
    violations: list[ValidationIssue] = field(default_factory=list)
    indeterminates: list[ValidationIssue] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)


@dataclass(frozen=True)
class EvidenceSnapshot:
    rows: list[dict[str, Any]]
    sha256: str


@dataclass(frozen=True)
class SearchCriteria:
    query: str | None
    limit: int
    offset: int
    artifact_id: str | None

    def __post_init__(self) -> None:
        if isinstance(self.limit, bool) or not isinstance(self.limit, int):
            raise PlanningInputError("分页条数必须是整数")
        if not 1 <= self.limit <= 50:
            raise PlanningInputError("分页条数必须在 1 到 50 之间")
        if isinstance(self.offset, bool) or not isinstance(self.offset, int):
            raise PlanningInputError("分页偏移必须是整数")
        if self.offset < 0:
            raise PlanningInputError("分页偏移不能小于 0")

    def pattern(self) -> str | None:
        if not self.query or not str(self.query).strip():
            return None
        stripped = str(self.query).strip()
        escaped = stripped.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"


@dataclass(frozen=True)
class SearchPage:
    items: list[dict[str, Any]]
    total: int


@dataclass(frozen=True)
class ReportSubmissionRecord:
    submission_id: str
    tenant_id: str
    session_id: str
    user_id: str
    tool_call_id: str | None
    operation_id: str | None
    submission_kind: str
    report_id: str | None
    payload: dict[str, Any]
    input_hash: str
    validation: dict[str, Any]
    validation_status: str
    passed: bool
    rule_set_version: str
    implementation_version: str
    evidence_snapshot: list[dict[str, Any]]
    evidence_hash: str
    reason: str


@dataclass(frozen=True)
class ReportPublicationRecord:
    artifact_id: str
    report_id: str
    submission_id: str
    tenant_id: str
    session_id: str
    user_id: str
    title: str
    goal: str
    card: dict[str, Any]
    payload: dict[str, Any]
    validation_id: str
    validation: dict[str, Any]
    rule_set_version: str
    implementation_version: str


@dataclass(frozen=True)
class SubmissionPlan:
    submission: ReportSubmissionRecord
    publication: ReportPublicationRecord | None
    result: SubmitExperimentPlanningReportOutput


@dataclass(frozen=True)
class ValidationPlan:
    submission: ReportSubmissionRecord
    result: ValidateExperimentPlanningReportOutput


class ReportPayloadPrecheck:
    """Structural and shared rule precheck before any run-log verification."""

    def __init__(self, rules: ArtifactPayloadRules | None = None) -> None:
        self._rules = rules or ArtifactPayloadRules()

    def parse(
        self, report: Mapping[str, Any] | ExperimentPlanningReportPayload
    ) -> ExperimentPlanningReportPayload:
        if isinstance(report, ExperimentPlanningReportPayload):
            candidate: Any = report.model_dump(mode="json")
        elif isinstance(report, Mapping):
            candidate = dict(report)
        else:
            raise PlanningInputError("实验规划报告必须是对象结构")
        violations = self._rules.violations(
            ArtifactType.EXPERIMENT_PLANNING_REPORT.value, candidate
        )
        if violations:
            raise PlanningInputError(
                violations[0].message,
                details={"violations": [v.model_dump(mode="json") for v in violations]},
            )
        return ExperimentPlanningReportPayload.model_validate(candidate)


class PlanVerificationPolicy:
    """Pure, fixed-code verification of planning report evidence and numbers."""

    RULE_SET_VERSION = "experiment-planning.evaluator-v1"
    IMPLEMENTATION_VERSION = "experiment-planning.policy-v1"
    DOMAIN = "experiment_planning_report"
    ABS_TOL = Decimal("1e-6")
    REL_TOL = Decimal("1e-6")

    def __init__(self, rules: ArtifactPayloadRules | None = None) -> None:
        self._rules = rules or ArtifactPayloadRules()

    def cited_tool_call_ids(self, payload: ExperimentPlanningReportPayload) -> list[str]:
        ids: list[str] = []
        for tc_id in [
            *(ref.tool_call_id for ref in payload.run_refs),
            *(metric.tool_call_id for metric in payload.quoted_metrics),
        ]:
            if tc_id not in ids:
                ids.append(tc_id)
        return ids

    def evaluate(
        self,
        payload: ExperimentPlanningReportPayload | Mapping[str, Any],
        evidence_rows: Sequence[RunLogRecord | Mapping[str, Any]],
        context: PlanVerificationContext,
    ) -> ValidationReport:
        model: ExperimentPlanningReportPayload | None
        payload_violations: list[ValidationIssue] = []
        raw_payload: dict[str, Any]
        try:
            model = (
                payload
                if isinstance(payload, ExperimentPlanningReportPayload)
                else ExperimentPlanningReportPayload.model_validate(payload)
            )
            raw_payload = model.model_dump(mode="json")
        except Exception:
            model = None
            raw_payload = dict(payload) if isinstance(payload, Mapping) else {}
            payload_violations.append(
                self._issue(
                    "payload_rule_violation",
                    "violation",
                    "报告结构不符合实验规划报告契约要求。",
                    "report",
                    "payload_structure",
                )
            )
        if self._has_non_finite(raw_payload):
            payload_violations.append(
                self._issue(
                    "non_finite_value",
                    "violation",
                    "报告包含非有限数值，不能参与确定性核验。",
                    "report",
                    "finite_numbers",
                )
            )
        safe_input = self._finite_safe(raw_payload)
        rule_violations = self._rules.violations(self.DOMAIN, safe_input)
        for violation in rule_violations:
            payload_violations.append(
                self._issue(
                    "payload_rule_violation",
                    "violation",
                    violation.message,
                    violation.path or "report",
                    violation.rule or "payload_rules",
                )
            )

        rows = [
            RunLogRecord.from_mapping(row) if isinstance(row, Mapping) else row
            for row in evidence_rows
        ]
        gate = self._source_gate(model, rows, context) if model is not None else None
        gate_results = gate.results if gate is not None else []
        violations = [*payload_violations, *(gate.violations if gate else [])]
        indeterminates = list(gate.indeterminates if gate else [])
        warnings = list(gate.warnings if gate else [])
        findings: list[dict[str, Any]] = []

        if not violations and not indeterminates and model is not None:
            param_v, param_w = self._parameter_checks(model, gate_results)
            metric_v = self._metric_checks(model, gate_results)
            obj_v, obj_w = self._objective_checks(model, gate_results)
            violations.extend([*param_v, *metric_v, *obj_v])
            warnings.extend([*param_w, *obj_w])

        findings = self._findings(model, violations, warnings, indeterminates)
        status = self._status(violations, indeterminates, warnings)
        scope = ValidationScope(
            domain="实验规划报告",
            covered=[
                "引用记录来自当前会话正式数值求解的来源与审核放行状态",
                "正式求解结果达到成功终态且运行编号一致",
                "声明参数与正式求解输入参数的一致性",
                "引用指标与正式计算实测值的容差一致性",
                "目标约束在声明容差内的满足情况",
            ],
            limitations=[
                "核验仅覆盖参数、引用指标与目标容差的一致性，不证明模型物理假设本身正确",
                "核验基于已投影到会话运行日志的记录，异步投影延迟可能造成暂时无法判定",
                "预检结果不是发布凭证，正式提交仍须独立核验与人工确认",
            ],
            required_inputs=[
                "模型目标与模型依据说明",
                "当前会话正式求解的工具调用标识与运行编号",
                "引用的实测指标键与原值",
            ],
        )
        return ValidationReport(
            validation_id=str(context.validation_id),
            domain=self.DOMAIN,
            status=status,
            scope=scope,
            input=safe_input,
            input_hash=ValidationReport.canonical_hash(safe_input),
            rule_set_version=self.RULE_SET_VERSION,
            implementation_version=self.IMPLEMENTATION_VERSION,
            findings=findings,
            violations=violations,
            warnings=warnings,
            indeterminate=indeterminates,
        )

    def evidence_snapshot(self, rows: Sequence[RunLogRecord]) -> EvidenceSnapshot:
        snapshots = sorted(
            (row.snapshot() for row in rows), key=lambda item: str(item["tool_call_id"])
        )
        digest = hashlib.sha256(
            json.dumps(
                snapshots, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        return EvidenceSnapshot(rows=snapshots, sha256=f"sha256:{digest}")

    def _source_gate(
        self,
        payload: ExperimentPlanningReportPayload | None,
        rows: list[RunLogRecord],
        context: PlanVerificationContext,
    ) -> ReferenceGateSummary:
        if payload is None:
            return ReferenceGateSummary(results=[])
        by_tc = self._index_rows(rows, context)
        pairs: list[tuple[str, str]] = []
        for ref in payload.run_refs:
            pair = (ref.tool_call_id, ref.run_id)
            if pair not in pairs:
                pairs.append(pair)
        for metric in payload.quoted_metrics:
            pair = (metric.tool_call_id, metric.run_id)
            if pair not in pairs:
                pairs.append(pair)
        results = [self._evaluate_reference(pair, by_tc, context) for pair in pairs]
        violations = [r.violation for r in results if r.violation is not None]
        indeterminates = [r.indeterminate for r in results if r.indeterminate is not None]
        warnings = [w for r in results for w in r.warnings]
        return ReferenceGateSummary(
            results=results,
            violations=violations,
            indeterminates=indeterminates,
            warnings=warnings,
        )

    def _index_rows(
        self, rows: list[RunLogRecord], context: PlanVerificationContext
    ) -> dict[str, RunLogRecord]:
        by_tc: dict[str, RunLogRecord] = {}
        for row in rows:
            if str(row.tenant_id) != str(context.tenant_id):
                continue
            existing = by_tc.get(row.tool_call_id)
            if existing is None or (
                str(existing.session_id) != str(context.session_id)
                and str(row.session_id) == str(context.session_id)
            ):
                by_tc[row.tool_call_id] = row
        return by_tc

    def _evaluate_reference(
        self,
        pair: tuple[str, str],
        by_tc: Mapping[str, RunLogRecord],
        context: PlanVerificationContext,
    ) -> ReferenceGateResult:
        tool_call_id, run_id = pair
        ref = f"run_refs:{tool_call_id}"
        row = by_tc.get(tool_call_id)
        if row is None:
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                None,
                indeterminate=self._issue(
                    "run_log_not_found",
                    "indeterminate",
                    "未查询到引用的正式运行记录，可能仍在异步同步中或标识有误，请稍后重试。",
                    ref,
                    "run_provenance",
                ),
            )
        if str(row.session_id) != str(context.session_id):
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                violation=self._issue(
                    "cross_session_reference",
                    "violation",
                    "正式证据必须来自当前会话的求解记录，跨会话引用不予采信。",
                    ref,
                    "run_provenance",
                ),
            )
        if row.tool_name == "Bash" or row.mcp_server == "sandbox-bash":
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                violation=self._issue(
                    "bash_not_formal_evidence",
                    "violation",
                    "草稿试跑属于非正式求解记录，不能作为实验规划报告的正式证据。",
                    ref,
                    "run_provenance",
                ),
            )
        if row.tool_name != "solve_model" or row.mcp_server != "numerics":
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                violation=self._issue(
                    "non_formal_evidence",
                    "violation",
                    "非正式求解记录：正式证据必须来自数值计算正式求解。",
                    ref,
                    "run_provenance",
                ),
            )
        if (
            row.review_result is None
            or not str(row.review_result).strip()
            or row.review_result == "deny"
        ):
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                violation=self._issue(
                    "unapproved_solve_record",
                    "violation",
                    "该次正式求解未获审核放行，不能作为实验规划报告的依据。",
                    ref,
                    "review_status",
                ),
            )
        if row.status not in {"success", "pending"}:
            labels = {
                "error": "执行异常",
                "timeout": "调用超时",
                "denied": "审核拒绝",
                "cancelled": "已取消",
            }
            label = labels.get(row.status, "异常")
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                violation=self._issue(
                    "solve_call_not_succeeded",
                    "violation",
                    f"正式求解调用未成功完成（状态：{label}），不能作为报告依据。",
                    ref,
                    "call_status",
                ),
            )
        output = row.output if isinstance(row.output, dict) else None
        run_status = output.get("run_status") if output is not None else None
        if (
            row.status == "pending"
            or output is None
            or output.get("pending") is True
            or run_status in {"queued", "running"}
            or not run_status
        ):
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                indeterminate=self._issue(
                    "solve_still_running",
                    "indeterminate",
                    "引用的正式计算尚未达到终态，请等待计算完成通知后再提交，稍后重试。",
                    ref,
                    "run_status",
                ),
            )
        if run_status in {"failed", "timeout"}:
            label = "求解失败" if run_status == "failed" else "计算超时"
            err_msg = output.get("error_message")
            suffix = (
                f"（{err_msg}）"
                if isinstance(err_msg, str)
                and err_msg.strip()
                and not any(
                    token in err_msg for token in ("MCP", "numerics", "solve_model", "Bash")
                )
                else ""
            )
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                violation=self._issue(
                    "run_not_succeeded",
                    "violation",
                    f"正式计算未成功完成，结果为{label}{suffix}，不能作为报告依据。",
                    ref,
                    "run_status",
                ),
            )
        if str(output.get("run_id") or "") != str(run_id):
            return ReferenceGateResult(
                tool_call_id,
                run_id,
                row,
                violation=self._issue(
                    "run_id_mismatch",
                    "violation",
                    "引用的运行编号与该次正式计算实际产出的编号不一致。",
                    ref,
                    "run_identity",
                ),
            )
        warnings: tuple[ValidationIssue, ...] = ()
        actual_params: dict[str, Any] = {}
        raw_params = row.input.get("params") if isinstance(row.input, dict) else None
        if not isinstance(row.input, dict) or not row.input or not isinstance(raw_params, dict):
            warnings = (
                self._issue(
                    "run_input_projection_incomplete",
                    "warning",
                    "正式求解调用的输入参数投影不完整，已回退使用求解结果中记录的参数进行核对。",
                    ref,
                    "parameter_consistency",
                ),
            )
            out_params = output.get("params")
            actual_params = dict(out_params) if isinstance(out_params, dict) else {}
        else:
            actual_params = dict(raw_params)
        return ReferenceGateResult(
            tool_call_id,
            run_id,
            row,
            warnings=warnings,
            actual_params=actual_params,
        )

    def _parameter_checks(
        self,
        payload: ExperimentPlanningReportPayload,
        gate_results: list[ReferenceGateResult],
    ) -> tuple[list[ValidationIssue], list[ValidationIssue]]:
        merged_params: dict[str, Any] = {}
        for result in gate_results:
            if result.usable:
                merged_params.update(result.actual_params)
        violations: list[ValidationIssue] = []
        warnings: list[ValidationIssue] = []
        for key, declared in payload.parameters.items():
            ref = f"parameters:{key}"
            if key not in merged_params:
                warnings.append(
                    self._issue(
                        "parameter_not_declared_in_run",
                        "warning",
                        "声明的某项参数未出现在正式求解参数表中，已作为模型内部参数保留并提示核对。",
                        ref,
                        "parameter_consistency",
                    )
                )
                continue
            actual = merged_params[key]
            if not self._is_finite_number(actual) or not self._within_param_tolerance(
                Decimal(str(declared)), Decimal(str(actual))
            ):
                violations.append(
                    self._issue(
                        "parameter_mismatch",
                        "violation",
                        "声明的模型输入参数与正式求解实际参数不一致，超出允许容差。",
                        ref,
                        "parameter_consistency",
                    )
                )
        return violations, warnings

    def _metric_checks(
        self,
        payload: ExperimentPlanningReportPayload,
        gate_results: list[ReferenceGateResult],
    ) -> list[ValidationIssue]:
        by_pair = {
            (r.tool_call_id, r.run_id): r for r in gate_results if r.usable and r.record is not None
        }
        violations: list[ValidationIssue] = []
        for index, metric in enumerate(payload.quoted_metrics):
            result = by_pair.get((metric.tool_call_id, metric.run_id))
            output = (
                result.record.output
                if result is not None and isinstance(result.record.output, dict)
                else {}
            )
            metrics = output.get("metrics")
            actual = metrics.get(metric.metric_key) if isinstance(metrics, dict) else None
            ref = f"quoted_metrics[{index}]"
            if not self._is_finite_number(actual):
                violations.append(
                    self._issue(
                        "metric_not_found",
                        "violation",
                        "引用的指标在正式计算结果中不存在或数值无效，请核对指标名称与来源。",
                        ref,
                        "metric_consistency",
                    )
                )
                continue
            if not self._within_param_tolerance(Decimal(str(metric.value)), Decimal(str(actual))):
                violations.append(
                    self._issue(
                        "quoted_metric_mismatch",
                        "violation",
                        "报告引用的指标值与正式计算实测值不一致，超出允许容差，请如实填写原值。",
                        ref,
                        "metric_consistency",
                    )
                )
        return violations

    def _objective_checks(
        self,
        payload: ExperimentPlanningReportPayload,
        gate_results: list[ReferenceGateResult],
    ) -> tuple[list[ValidationIssue], list[ValidationIssue]]:
        if not payload.objective_constraints:
            return (
                [],
                [
                    self._issue(
                        "no_objective_constraints_declared",
                        "warning",
                        "报告未声明可量化的目标约束，仅核对了引用来源、参数与指标一致性。",
                        "objective_constraints",
                        "objective_consistency",
                    )
                ],
            )
        usable = [r for r in gate_results if r.usable and r.record is not None]
        observed: dict[str, Any] = {}
        by_tc = {r.tool_call_id: r.record for r in usable if r.record is not None}
        for metric in payload.quoted_metrics:
            row = by_tc.get(metric.tool_call_id)
            output = row.output if row is not None and isinstance(row.output, dict) else {}
            metrics = output.get("metrics")
            if isinstance(metrics, dict) and self._is_finite_number(metrics.get(metric.metric_key)):
                observed.setdefault(metric.metric_key, metrics[metric.metric_key])
        for result in usable:
            record = result.record
            metrics = (
                record.output.get("metrics")
                if record is not None and isinstance(record.output, dict)
                else None
            )
            if isinstance(metrics, dict):
                for key, value in metrics.items():
                    if self._is_finite_number(value):
                        observed.setdefault(key, value)
        violations: list[ValidationIssue] = []
        for index, constraint in enumerate(payload.objective_constraints):
            value = observed.get(constraint.metric_key)
            ref = f"objective_constraints[{index}]"
            if value is None or not self._is_finite_number(value):
                violations.append(
                    self._issue(
                        "objective_constraint_violated",
                        "violation",
                        "目标约束关联的指标未在已核验的正式计算结果中找到，无法满足目标约束。",
                        ref,
                        "objective_consistency",
                    )
                )
                continue
            diff = abs(Decimal(str(value)) - Decimal(str(constraint.target)))
            if diff > Decimal(str(constraint.tolerance)):
                violations.append(
                    self._issue(
                        "objective_constraint_violated",
                        "violation",
                        "声明的目标约束未满足：实测指标未落在目标值允许的容差范围内。",
                        ref,
                        "objective_consistency",
                    )
                )
        return violations, []

    def _within_param_tolerance(self, a: Decimal, b: Decimal) -> bool:
        diff = abs(a - b)
        bound = max(self.ABS_TOL, self.REL_TOL * max(abs(a), abs(b)))
        return diff <= bound

    @staticmethod
    def _is_finite_number(value: Any) -> bool:
        return (
            isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
        )

    def _has_non_finite(self, value: Any) -> bool:
        if isinstance(value, bool) or value is None or isinstance(value, str):
            return False
        if isinstance(value, int | float):
            return not math.isfinite(value)
        if isinstance(value, Mapping):
            return any(self._has_non_finite(v) for v in value.values())
        if isinstance(value, list | tuple):
            return any(self._has_non_finite(v) for v in value)
        return False

    def _finite_safe(self, value: Any) -> Any:
        if isinstance(value, bool) or value is None or isinstance(value, str):
            return value
        if isinstance(value, int | float):
            return value if math.isfinite(value) else str(value)
        if isinstance(value, Mapping):
            return {str(k): self._finite_safe(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self._finite_safe(v) for v in value]
        return str(value)

    @staticmethod
    def _status(
        violations: list[ValidationIssue],
        indeterminates: list[ValidationIssue],
        warnings: list[ValidationIssue],
    ) -> ValidationStatus:
        if violations:
            return ValidationStatus.FAILED
        if indeterminates:
            return ValidationStatus.INDETERMINATE
        if warnings:
            return ValidationStatus.PASSED_WITH_WARNINGS
        return ValidationStatus.PASSED

    @staticmethod
    def _issue(
        code: str, kind: Any, message: str, input_ref: str, rule_key: str
    ) -> ValidationIssue:
        return ValidationIssue(
            code=code,
            kind=kind,
            message=message,
            input_ref=input_ref,
            rule_key=rule_key,
        )

    @staticmethod
    def _findings(
        model: ExperimentPlanningReportPayload | None,
        violations: list[ValidationIssue],
        warnings: list[ValidationIssue],
        indeterminates: list[ValidationIssue],
    ) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        grouped = (
            ("violation", violations),
            ("indeterminate", indeterminates),
            ("warning", warnings),
        )
        for kind, issues in grouped:
            for issue in issues:
                findings.append(
                    {
                        "rule_key": issue.rule_key,
                        "code": issue.code,
                        "kind": kind,
                        "passed": False,
                        "input_ref": issue.input_ref,
                    }
                )
        return findings


class ReportPublicationBuilder:
    """Builds append-only audit records and verified artifact cards with bound reports."""

    def normalize_operation_id(self, operation_id: str | None) -> str | None:
        if operation_id is None:
            return None
        text = str(operation_id).strip()
        if not text:
            return None
        if len(text) > 200:
            raise PlanningInputError("幂等标识长度不能超过 200 字符")
        return text

    def lock_key(self, tenant_id: str, operation_id: str | None) -> str:
        return f"{tenant_id}:{operation_id or ''}"

    def resolve_idempotent(
        self,
        existing: ReportSubmissionRecord | None,
        input_hash: str,
    ) -> ReportSubmissionRecord | None:
        if existing is None:
            return None
        if existing.input_hash != input_hash:
            raise PlanningInputError(
                "同一幂等标识已用于内容不同的实验规划报告提交，请更换标识后重试",
                details={"category": "idempotency_conflict"},
            )
        return existing

    def reconstruct_submission(
        self,
        submission: ReportSubmissionRecord,
        publication: ReportPublicationRecord | None,
    ) -> SubmitExperimentPlanningReportOutput:
        validation = ValidationReport.model_validate(submission.validation)
        card = ArtifactCard.model_validate(publication.card) if publication else None
        report_id = publication.report_id if publication is not None else None
        return SubmitExperimentPlanningReportOutput(
            ok=True,
            published=publication is not None and submission.passed,
            submission_id=submission.submission_id,
            report_id=report_id,
            validation=validation,
            artifact_card=card,
            reason=submission.reason,
        )

    def build_publish_plan(
        self,
        actor: PlanningActor,
        operation_id: str | None,
        tool_call_id: str | None,
        payload_model: ExperimentPlanningReportPayload,
        validation: ValidationReport,
        snapshot: EvidenceSnapshot,
    ) -> SubmissionPlan:
        submission_id = str(Uuid7.new())
        card_payload = payload_model.model_dump(mode="json")
        op_id = self.normalize_operation_id(operation_id)
        if validation.passed:
            report_id = str(Uuid7.new())
            bound = validation.bind_artifact(report_id, card_payload)
            card = ArtifactCard(
                artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
                title=self.card_title(payload_model),
                summary=self.card_summary(payload_model, bound),
                payload=card_payload,
                refs=[],
                supersedes_artifact_id=None,
                revision=1,
                artifact_id=UUID(report_id),
                validation=bound,
                validation_state=ArtifactValidationState.VERIFIED,
            )
            card_dict = card.model_dump(mode="json")
            validation_dict = bound.model_dump(mode="json")
            reason = self.submit_reason(bound)
            submission = self._submission(
                submission_id=submission_id,
                actor=actor,
                tool_call_id=tool_call_id,
                operation_id=op_id,
                submission_kind="submit",
                report_id=report_id,
                card_payload=card_payload,
                validation_dict=validation_dict,
                validation=bound,
                snapshot=snapshot,
                reason=reason,
            )
            publication = ReportPublicationRecord(
                artifact_id=report_id,
                report_id=report_id,
                submission_id=submission_id,
                tenant_id=actor.tenant_id,
                session_id=str(actor.session_id or ""),
                user_id=actor.user_id,
                title=card.title,
                goal=payload_model.goal,
                card=card_dict,
                payload=card_payload,
                validation_id=bound.validation_id,
                validation=validation_dict,
                rule_set_version=bound.rule_set_version,
                implementation_version=bound.implementation_version,
            )
            result = SubmitExperimentPlanningReportOutput(
                ok=True,
                published=True,
                submission_id=submission_id,
                report_id=report_id,
                validation=bound,
                artifact_card=card,
                reason=reason,
            )
            return SubmissionPlan(submission=submission, publication=publication, result=result)

        validation_dict = validation.model_dump(mode="json")
        reason = self.submit_reason(validation)
        submission = self._submission(
            submission_id=submission_id,
            actor=actor,
            tool_call_id=tool_call_id,
            operation_id=op_id,
            submission_kind="submit",
            report_id=None,
            card_payload=card_payload,
            validation_dict=validation_dict,
            validation=validation,
            snapshot=snapshot,
            reason=reason,
        )
        result = SubmitExperimentPlanningReportOutput(
            ok=True,
            published=False,
            submission_id=submission_id,
            report_id=None,
            validation=validation,
            artifact_card=None,
            reason=reason,
        )
        return SubmissionPlan(submission=submission, publication=None, result=result)

    def build_validate_plan(
        self,
        actor: PlanningActor,
        tool_call_id: str | None,
        payload_model: ExperimentPlanningReportPayload,
        validation: ValidationReport,
        snapshot: EvidenceSnapshot,
    ) -> ValidationPlan:
        submission_id = str(Uuid7.new())
        card_payload = payload_model.model_dump(mode="json")
        reason = self.validate_reason(validation)
        submission = self._submission(
            submission_id=submission_id,
            actor=actor,
            tool_call_id=tool_call_id,
            operation_id=None,
            submission_kind="validate_only",
            report_id=None,
            card_payload=card_payload,
            validation_dict=validation.model_dump(mode="json"),
            validation=validation,
            snapshot=snapshot,
            reason=reason,
        )
        result = ValidateExperimentPlanningReportOutput(
            ok=True,
            submission_id=submission_id,
            validation=validation,
            reason=reason,
        )
        return ValidationPlan(submission=submission, result=result)

    def card_title(self, payload_model: ExperimentPlanningReportPayload) -> str:
        title = payload_model.goal.strip()[:80]
        return title or "实验规划报告"

    def card_summary(
        self, payload_model: ExperimentPlanningReportPayload, validation: ValidationReport
    ) -> str:
        label = self.status_label(validation)
        warn_part = f"，附 {len(validation.warnings)} 条提示" if validation.warnings else ""
        return (
            f"实验规划报告核验{label}{warn_part}；"
            f"共核对 {len(payload_model.run_refs)} 项正式求解引用与 "
            f"{len(payload_model.quoted_metrics)} 项引用指标。"
        )

    def status_label(self, validation: ValidationReport) -> str:
        labels = {
            ValidationStatus.PASSED: "通过",
            ValidationStatus.PASSED_WITH_WARNINGS: "通过（附提示）",
            ValidationStatus.FAILED: "未通过",
            ValidationStatus.INDETERMINATE: "暂无法判定",
        }
        return labels.get(validation.status, "未通过")

    def submit_reason(self, validation: ValidationReport) -> str:
        if validation.status is ValidationStatus.PASSED:
            return "核验通过：引用来源、参数、指标与目标约束均符合要求，已生成核验产物卡片。"
        if validation.status is ValidationStatus.PASSED_WITH_WARNINGS:
            return (
                "核验通过（附提示）：核心引用与数值一致，存在提示项供复核，"
                "已生成核验产物卡片，请结合提示内容审阅。"
            )
        if validation.status is ValidationStatus.INDETERMINATE:
            return (
                "暂无法完成核验判定：部分引用证据尚未就绪或仍在运行，未生成产物卡片，"
                "请稍后重试或等待计算完成通知。"
            )
        return (
            "核验未通过：报告引用的证据来源或数值核验存在不符，未生成产物卡片，"
            "请查看核验意见修正后重新提交。"
        )

    def validate_reason(self, validation: ValidationReport) -> str:
        base = self.submit_reason(validation)
        return f"预检完成（{self.status_label(validation)}）：{base} 预检结果不发布正式产物。"

    def _submission(
        self,
        *,
        submission_id: str,
        actor: PlanningActor,
        tool_call_id: str | None,
        operation_id: str | None,
        submission_kind: str,
        report_id: str | None,
        card_payload: dict[str, Any],
        validation_dict: dict[str, Any],
        validation: ValidationReport,
        snapshot: EvidenceSnapshot,
        reason: str,
    ) -> ReportSubmissionRecord:
        return ReportSubmissionRecord(
            submission_id=submission_id,
            tenant_id=actor.tenant_id,
            session_id=str(actor.session_id or ""),
            user_id=actor.user_id,
            tool_call_id=tool_call_id,
            operation_id=operation_id,
            submission_kind=submission_kind,
            report_id=report_id,
            payload=card_payload,
            input_hash=validation.input_hash,
            validation=validation_dict,
            validation_status=validation.status.value,
            passed=bool(validation.passed),
            rule_set_version=validation.rule_set_version,
            implementation_version=validation.implementation_version,
            evidence_snapshot=snapshot.rows,
            evidence_hash=snapshot.sha256,
            reason=reason,
        )

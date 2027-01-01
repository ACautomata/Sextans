from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import (
    ArtifactCard,
    ArtifactPayloadRules,
    ArtifactType,
    ExperimentPlanningReportPayload,
    SubmitExperimentPlanningReportOutput,
    ValidationReport,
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
            raise PlanningIdentityError("缺少会话身份信息，无法保存实验规划报告")
        return str(self.session_id)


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
    report_id: str
    payload: dict[str, Any]
    input_hash: str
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


@dataclass(frozen=True)
class SubmissionPlan:
    submission: ReportSubmissionRecord
    publication: ReportPublicationRecord
    result: SubmitExperimentPlanningReportOutput


class ReportPayloadPrecheck:
    """Structural and shared contract rule precheck for experiment planning reports."""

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


class ReportPublicationBuilder:
    """Builds append-only submission audit records and plain artifact cards."""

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
        card = ArtifactCard.model_validate(publication.card) if publication else None
        report_id = publication.report_id if publication is not None else None
        return SubmitExperimentPlanningReportOutput(
            ok=True,
            published=publication is not None,
            submission_id=submission.submission_id,
            report_id=report_id,
            artifact_card=card,
            reason=submission.reason,
        )

    def build_plan(
        self,
        actor: PlanningActor,
        operation_id: str | None,
        tool_call_id: str | None,
        payload_model: ExperimentPlanningReportPayload,
    ) -> SubmissionPlan:
        submission_id = str(Uuid7.new())
        report_id = str(Uuid7.new())
        card_payload = payload_model.model_dump(mode="json")
        op_id = self.normalize_operation_id(operation_id)
        card = ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLANNING_REPORT,
            title=self.card_title(payload_model),
            summary=self.card_summary(payload_model),
            payload=card_payload,
            refs=[],
            supersedes_artifact_id=None,
            revision=1,
            artifact_id=UUID(report_id),
        )
        card_dict = card.model_dump(mode="json")
        reason = self.submit_reason()
        submission = self._submission(
            submission_id=submission_id,
            actor=actor,
            tool_call_id=tool_call_id,
            operation_id=op_id,
            report_id=report_id,
            payload=card_payload,
            input_hash=ValidationReport.canonical_hash(card_payload),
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
        )
        result = SubmitExperimentPlanningReportOutput(
            ok=True,
            published=True,
            submission_id=submission_id,
            report_id=report_id,
            artifact_card=card,
            reason=reason,
        )
        return SubmissionPlan(submission=submission, publication=publication, result=result)

    def card_title(self, payload_model: ExperimentPlanningReportPayload) -> str:
        title = payload_model.goal.strip()[:80]
        return title or "实验规划报告"

    def card_summary(self, payload_model: ExperimentPlanningReportPayload) -> str:
        return (
            f"实验规划报告，包含 {len(payload_model.quoted_metrics)} 项引用指标"
            f"与 {len(payload_model.sections)} 个规划章节。"
        )

    def submit_reason(self) -> str:
        return "结构预检通过，实验规划报告已作为产物卡片发布。"

    def _submission(
        self,
        *,
        submission_id: str,
        actor: PlanningActor,
        tool_call_id: str | None,
        operation_id: str | None,
        report_id: str,
        payload: dict[str, Any],
        input_hash: str,
        reason: str,
    ) -> ReportSubmissionRecord:
        return ReportSubmissionRecord(
            submission_id=submission_id,
            tenant_id=actor.tenant_id,
            session_id=str(actor.session_id or ""),
            user_id=actor.user_id,
            tool_call_id=tool_call_id,
            operation_id=operation_id,
            report_id=report_id,
            payload=payload,
            input_hash=input_hash,
            reason=reason,
        )

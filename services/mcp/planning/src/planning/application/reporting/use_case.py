from __future__ import annotations

from typing import Any

from sextans.common import Uuid7
from sextans.contracts import (
    ExperimentPlanningReportPayload,
    SubmitExperimentPlanningReportOutput,
    ValidateExperimentPlanningReportOutput,
    ValidationReport,
)

from planning.application.reporting.model import (
    PlanningActor,
    PlanVerificationContext,
    PlanVerificationPolicy,
    ReportPayloadPrecheck,
    ReportPublicationBuilder,
    ReportPublicationRecord,
    SearchCriteria,
    SearchPage,
    SubmissionPlan,
)
from planning.application.reporting.repository import (
    ReportRepository,
    ReportTransaction,
    RunLogRepository,
)


class SubmitExperimentPlanningReport:
    def __init__(
        self,
        runs: RunLogRepository,
        reports: ReportRepository,
        policy: PlanVerificationPolicy | None = None,
        precheck: ReportPayloadPrecheck | None = None,
        builder: ReportPublicationBuilder | None = None,
    ) -> None:
        self._runs = runs
        self._reports = reports
        self._policy = policy or PlanVerificationPolicy()
        self._precheck = precheck or ReportPayloadPrecheck()
        self._builder = builder or ReportPublicationBuilder()

    async def execute(
        self,
        actor: PlanningActor,
        report: dict[str, Any],
        operation_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> SubmitExperimentPlanningReportOutput:
        actor.ensure_publisher()
        tenant_id = actor.require_tenant()
        session_id = actor.require_session()
        payload = self._precheck.parse(report)
        op_id = self._builder.normalize_operation_id(operation_id)
        input_hash = ValidationReport.canonical_hash(payload.model_dump(mode="json"))
        lock_key = self._builder.lock_key(tenant_id, op_id)

        async with self._reports.transaction(tenant_id, lock_key) as tx:
            replayed = await self._replay(tx, tenant_id, op_id, input_hash)
            if replayed is not None:
                return replayed
            plan = await self._verify_and_plan(actor, session_id, op_id, tool_call_id, payload)
            await tx.insert_submission(plan.submission)
            if plan.publication is not None:
                await tx.insert_publication(plan.publication)
            return plan.result

    async def _replay(
        self,
        tx: ReportTransaction,
        tenant_id: str,
        operation_id: str | None,
        input_hash: str,
    ) -> SubmitExperimentPlanningReportOutput | None:
        existing = await tx.find_submission_by_operation(tenant_id, operation_id)
        resolved = self._builder.resolve_idempotent(existing, input_hash)
        if resolved is None:
            return None
        publication = await tx.find_publication_by_submission(resolved.submission_id)
        return self._builder.reconstruct_submission(resolved, publication)

    async def _verify_and_plan(
        self,
        actor: PlanningActor,
        session_id: str,
        operation_id: str | None,
        tool_call_id: str | None,
        payload: ExperimentPlanningReportPayload,
    ) -> SubmissionPlan:
        rows = await self._runs.find_by_tool_call_ids(
            actor.tenant_id, self._policy.cited_tool_call_ids(payload)
        )
        snapshot = self._policy.evidence_snapshot(rows)
        validation = self._policy.evaluate(
            payload,
            rows,
            PlanVerificationContext(
                tenant_id=actor.tenant_id,
                session_id=session_id,
                validation_id=str(Uuid7.new()),
            ),
        )
        return self._builder.build_publish_plan(
            actor, operation_id, tool_call_id, payload, validation, snapshot
        )


class ValidateExperimentPlanningReport:
    def __init__(
        self,
        runs: RunLogRepository,
        reports: ReportRepository,
        policy: PlanVerificationPolicy | None = None,
        precheck: ReportPayloadPrecheck | None = None,
        builder: ReportPublicationBuilder | None = None,
    ) -> None:
        self._runs = runs
        self._reports = reports
        self._policy = policy or PlanVerificationPolicy()
        self._precheck = precheck or ReportPayloadPrecheck()
        self._builder = builder or ReportPublicationBuilder()

    async def execute(
        self,
        actor: PlanningActor,
        report: dict[str, Any],
        tool_call_id: str | None = None,
    ) -> ValidateExperimentPlanningReportOutput:
        tenant_id = actor.require_tenant()
        session_id = actor.require_session()
        payload = self._precheck.parse(report)
        rows = await self._runs.find_by_tool_call_ids(
            tenant_id, self._policy.cited_tool_call_ids(payload)
        )
        snapshot = self._policy.evidence_snapshot(rows)
        validation = self._policy.evaluate(
            payload,
            rows,
            PlanVerificationContext(
                tenant_id=tenant_id,
                session_id=session_id,
                validation_id=str(Uuid7.new()),
            ),
        )
        plan = self._builder.build_validate_plan(actor, tool_call_id, payload, validation, snapshot)
        async with self._reports.transaction(tenant_id, f"{tenant_id}:") as tx:
            await tx.insert_submission(plan.submission)
        return plan.result


class SearchExperimentPlanningReports:
    def __init__(self, reports: ReportRepository) -> None:
        self._reports = reports

    async def execute(
        self,
        actor: PlanningActor,
        query: str | None = None,
        limit: int = 10,
        offset: int = 0,
        artifact_id: str | None = None,
    ) -> SearchPage:
        tenant_id = actor.require_tenant()
        criteria = SearchCriteria(query=query, limit=limit, offset=offset, artifact_id=artifact_id)
        return await self._reports.search_publications(tenant_id, criteria)


class GetValidationReport:
    def __init__(self, reports: ReportRepository) -> None:
        self._reports = reports

    async def execute(self, actor: PlanningActor, validation_id: str) -> dict[str, Any] | None:
        tenant_id = actor.require_tenant()
        publication: (
            ReportPublicationRecord | None
        ) = await self._reports.find_publication_by_validation(tenant_id, validation_id)
        return publication.card if publication is not None else None

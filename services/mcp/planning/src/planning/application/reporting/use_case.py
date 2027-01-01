from __future__ import annotations

from typing import Any

from sextans.contracts import SubmitExperimentPlanningReportOutput, ValidationReport

from planning.application.reporting.model import (
    PlanningActor,
    ReportPayloadPrecheck,
    ReportPublicationBuilder,
    SearchCriteria,
    SearchPage,
)
from planning.application.reporting.repository import (
    ReportRepository,
    ReportTransaction,
)


class SubmitExperimentPlanningReport:
    def __init__(
        self,
        reports: ReportRepository,
        precheck: ReportPayloadPrecheck | None = None,
        builder: ReportPublicationBuilder | None = None,
    ) -> None:
        self._reports = reports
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
        actor.require_session()
        payload = self._precheck.parse(report)
        op_id = self._builder.normalize_operation_id(operation_id)
        input_hash = ValidationReport.canonical_hash(payload.model_dump(mode="json"))
        lock_key = self._builder.lock_key(tenant_id, op_id)

        async with self._reports.transaction(tenant_id, lock_key) as tx:
            replayed = await self._replay(tx, tenant_id, op_id, input_hash)
            if replayed is not None:
                return replayed
            plan = self._builder.build_plan(actor, op_id, tool_call_id, payload)
            await tx.insert_submission(plan.submission)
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

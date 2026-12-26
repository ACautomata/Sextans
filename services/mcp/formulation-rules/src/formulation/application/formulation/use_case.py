from __future__ import annotations

from uuid import UUID

from sextans.contracts import (
    FindSimilarFormulationsOutput,
    SimilarFormulationRecord,
    ValidateAndPublishFormulationOutput,
    ValidateFormulationOutput,
    ValidationFinding,
)

from formulation.application.formulation.model import (
    DEFAULT_CANDIDATE_NAME,
    Formulation,
    FormulationCandidate,
    FormulationSimilarity,
    FormulationSpec,
    FormulationValidation,
    ValidateFormulationRequest,
)
from formulation.application.formulation.publication import FormulationPublication
from formulation.application.formulation.repository import FormulationRepository

SIMILAR_FORMULATION_LIMIT = 5


class ValidateFormulation:
    """Evaluate the tenant's active rules against a candidate formulation."""

    def __init__(self, repository: FormulationRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        tenant_id: UUID,
        components: object,
        process_params: object = None,
        name: object = None,
    ) -> ValidateFormulationOutput:
        request = ValidateFormulationRequest.from_request(components, process_params, name)
        rules = await self._repository.list_active_rules(tenant_id)
        report = (
            FormulationPublication()
            .evaluate(tenant_id, "standalone-validation", request, rules, publish=False)
            .report
        )
        validation = FormulationValidation(
            tuple(ValidationFinding.model_validate(finding) for finding in report.findings),
            indeterminate=report.status == "indeterminate",
        )
        candidate = FormulationCandidate(
            name=request.name or DEFAULT_CANDIDATE_NAME,
            components=request.components,
            process_params=request.process_params,
            validation=validation,
        )
        # Standalone validation is evidence only; only the idempotent atomic
        # publication use case may create an authoritative candidate card.
        return ValidateFormulationOutput(
            passed=report.passed,
            report=validation.to_report(),
            validation=report,
            artifact_card=None,
            summary=candidate.summary() + "；独立核验不是发布凭证",
        )


class FindSimilarFormulations:
    """Rank the tenant's historical formulations by deterministic similarity to a spec."""

    def __init__(self, repository: FormulationRepository) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID, spec: object) -> FindSimilarFormulationsOutput:
        query = FormulationSpec.from_request(spec)
        formulations = await self._repository.list_formulations(tenant_id)
        scored = self._rank(formulations, query)
        items = [formulation.to_record(similarity) for formulation, similarity in scored]
        total = len(items)
        shown = items[:SIMILAR_FORMULATION_LIMIT]
        return FindSimilarFormulationsOutput(
            spec=query.to_query(),
            items=shown,
            total=total,
            summary=self._summary(shown, total),
        )

    @staticmethod
    def _rank(
        formulations: list[Formulation], spec: FormulationSpec
    ) -> list[tuple[Formulation, FormulationSimilarity]]:
        matches: list[tuple[Formulation, FormulationSimilarity]] = []
        for formulation in formulations:
            similarity = formulation.similarity_to(spec)
            if similarity.score > 0:
                matches.append((formulation, similarity))
        matches.sort(key=lambda item: (-item[1].score, item[0].name))
        return matches

    @staticmethod
    def _summary(items: list[SimilarFormulationRecord], total: int) -> str:
        if total == 0:
            return "未找到相似的历史配方"
        top = items[0]
        return f"找到 {total} 个相似配方，最相似：{top.name}（相似度 {top.similarity:.2f}）"


class ValidateAndPublishFormulation:
    """Validate and save the exact proposal as one idempotent local transaction."""

    def __init__(self, repository: FormulationRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        tenant_id: UUID,
        operation_id: str,
        components: object,
        process_params: object = None,
        name: object = None,
    ) -> ValidateAndPublishFormulationOutput:
        request = ValidateFormulationRequest.from_request(components, process_params, name)
        rules = await self._repository.list_active_rules(tenant_id)
        publication = FormulationPublication().evaluate(tenant_id, operation_id, request, rules)
        publication = await self._repository.publish(tenant_id, publication)
        return ValidateAndPublishFormulationOutput(
            operation_id=operation_id,
            validation=publication.report,
            artifact_card=publication.card,
            summary=(
                "已核验并发布；仅通过当前编码规则，仍需人工确认有后果的动作"
                if publication.report.passed
                else "未发布已核验候选；请根据核验报告修正或补充依据"
            ),
        )

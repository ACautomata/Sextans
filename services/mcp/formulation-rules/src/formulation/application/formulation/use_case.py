from __future__ import annotations

from uuid import UUID

from sextans_contracts import (
    FindSimilarFormulationsOutput,
    SimilarFormulationRecord,
    ValidateFormulationOutput,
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
        findings = tuple(
            rule.evaluate(request.components, request.process_params) for rule in rules
        )
        validation = FormulationValidation(findings)
        candidate = FormulationCandidate(
            name=request.name or DEFAULT_CANDIDATE_NAME,
            components=request.components,
            process_params=request.process_params,
            validation=validation,
        )
        return ValidateFormulationOutput(
            passed=validation.passed,
            report=validation.to_report(),
            artifact_card=candidate.to_artifact_card(),
            summary=candidate.summary(),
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

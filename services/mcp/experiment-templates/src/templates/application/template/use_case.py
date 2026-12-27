from __future__ import annotations

from uuid import UUID

from sextans.contracts import (
    ArtifactPayloadRules,
    ArtifactType,
    ListTemplatesOutput,
    RenderExperimentPlanOutput,
)

from templates.application.template.model import (
    ExperimentTemplate,
    InvalidTemplateBody,
    RenderRequest,
    TemplateNotFound,
)
from templates.application.template.repository import TemplateRepository


class ListTemplates:
    """List the latest active version of each template available to the tenant."""

    def __init__(self, repository: TemplateRepository) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID) -> ListTemplatesOutput:
        templates = await self._repository.list_templates(tenant_id)
        latest: dict[str, ExperimentTemplate] = {}
        for template in templates:
            if not template.active:
                continue
            current = latest.get(template.name)
            if current is None or template.version > current.version:
                latest[template.name] = template
        items = [latest[name].to_summary() for name in sorted(latest)]
        total = len(items)
        summary = f"共 {total} 个可用实验模板" if total else "暂无可用实验模板"
        return ListTemplatesOutput(items=items, total=total, summary=summary)


class RenderExperimentPlan:
    """Render an experiment plan from the tenant's active template version."""

    def __init__(self, repository: TemplateRepository) -> None:
        self._repository = repository

    async def execute(
        self, tenant_id: UUID, template_id: object, params: object
    ) -> RenderExperimentPlanOutput:
        request = RenderRequest.from_request(template_id, params)
        template = await self._resolve(tenant_id, request)
        if template is None:
            raise TemplateNotFound(request.ref.label())
        payload = template.render(request.params)
        card = template.to_artifact_card(payload)
        ArtifactPayloadRules().validate(ArtifactType.EXPERIMENT_PLAN.value, card.payload)
        return RenderExperimentPlanOutput(
            template_id=template.name,
            template_name=payload.template_name,
            template_version=template.version,
            artifact_card=card,
            summary=card.summary,
        )

    async def _resolve(
        self, tenant_id: UUID, request: RenderRequest
    ) -> ExperimentTemplate | None:
        ref = request.ref
        if ref.version is not None:
            return await self._repository.get_active_template(
                tenant_id, ref.name, ref.version
            )
        return await self._repository.get_latest_active_template(tenant_id, ref.name)


__all__ = ["InvalidTemplateBody", "ListTemplates", "RenderExperimentPlan"]

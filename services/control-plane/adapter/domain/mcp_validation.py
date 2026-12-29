from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

from application.artifact.model import InvalidArtifactInput
from django.conf import settings
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sextans.common import InternalToken
from sextans.contracts import ArtifactCard


class McpValidationAuthorizer:
    """Retrieve authoritative reports with a short-lived, tenant-scoped service token."""

    @staticmethod
    def endpoint(domain: str) -> tuple[str, str]:
        if domain == "molecule_candidates":
            return settings.MCP_PROPERTIES_SCOPE, settings.MCP_PROPERTIES_URL
        if domain == "experiment_planning_report":
            return settings.MCP_PLANNING_SCOPE, settings.MCP_PLANNING_URL
        return settings.MCP_FORMULATION_SCOPE, settings.MCP_FORMULATION_URL

    async def read_report(
        self, transport: StreamableHttpTransport, validation_id: UUID
    ) -> object:
        async with Client(transport) as client:
            return await client.call_tool_mcp(
                "get_validation_report", {"validation_id": str(validation_id)}
            )

    def fetch(
        self, tenant_id: UUID, validation_id: UUID, domain: str = "formulation_candidates"
    ) -> ArtifactCard | None:
        scope, url = self.endpoint(domain)
        token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(tenant_id),
            user_id="control-plane-validation",
            request_id=uuid4().hex,
            scope=scope,
        )
        try:
            transport = StreamableHttpTransport(
                url,
                headers={"Authorization": f"Bearer {token}"},
            )
            result = asyncio.run(self.read_report(transport, validation_id))
        except Exception as exc:
            raise InvalidArtifactInput("权威核验服务暂不可用，未保存产物") from exc
        payload = result.structured_content or {}
        if payload.get("ok") is False:
            if payload.get("error", {}).get("code") == "NOT_FOUND":
                return None
            raise InvalidArtifactInput("权威核验服务拒绝或无法确认报告")
        try:
            return ArtifactCard.model_validate(payload["artifact_card"])
        except (KeyError, ValueError) as exc:
            raise InvalidArtifactInput("权威核验报告格式无效") from exc

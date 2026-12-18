from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from sextans_common.mcp_auth import InternalJwtVerifier
from sextans_contracts import MCPError, MCPErrorCode, MCPErrorEnvelope

from formulation.application.formulation.model import (
    InvalidFormulationQuery,
    InvalidRuleExpression,
)
from formulation.application.formulation.repository import FormulationRepository
from formulation.application.formulation.use_case import (
    FindSimilarFormulations,
    ValidateFormulation,
)
from formulation.config import Settings

logger = logging.getLogger(__name__)


class MissingTenantIdentity(ValueError):
    pass


class FormulationToolbox:
    """Tool handlers: validate input, delegate to use cases, always return an envelope."""

    def __init__(self, repository: FormulationRepository) -> None:
        self._repository = repository

    @staticmethod
    def _tenant_id() -> UUID:
        access = get_access_token()
        claims = dict(access.claims or {}) if access is not None else {}
        tenant = claims.get("tenant_id")
        if not tenant:
            raise MissingTenantIdentity("missing tenant_id claim")
        return UUID(str(tenant))

    @staticmethod
    def _error(
        code: MCPErrorCode,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        envelope = MCPErrorEnvelope(
            error=MCPError(
                code=code,
                message=message,
                retryable=retryable,
                details=details or {},
            )
        )
        return envelope.model_dump(mode="json")

    async def validate_formulation(
        self,
        components: list[dict[str, Any]],
        process_params: dict[str, Any] | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """校验候选配方的相容性、安全、成本与法规约束，返回规则校验报告与候选配方产物卡片。"""
        try:
            tenant_id = self._tenant_id()
            output = await ValidateFormulation(self._repository).execute(
                tenant_id, components, process_params, name
            )
        except (InvalidFormulationQuery, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except InvalidRuleExpression as exc:
            logger.exception("validate_formulation hit an invalid rule expression")
            return self._error(
                MCPErrorCode.DATA_MISSING,
                f"配方规则配置无效：{exc}",
                details={"reason": "invalid_rule_expression"},
            )
        except Exception:
            logger.exception("validate_formulation failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "配方规则库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    async def find_similar_formulations(self, spec: dict[str, Any]) -> dict[str, Any]:
        """按配方组成与工艺参数检索历史相似配方，返回相似度与匹配理由。"""
        try:
            tenant_id = self._tenant_id()
            output = await FindSimilarFormulations(self._repository).execute(tenant_id, spec)
        except (InvalidFormulationQuery, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("find_similar_formulations failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "配方规则库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")


class FormulationMcpServer:
    """Builds the FastMCP server exposing the formulation-rules tools."""

    def __init__(self, repository: FormulationRepository, settings: Settings) -> None:
        self._toolbox = FormulationToolbox(repository)
        self._settings = settings

    def build(self) -> FastMCP:
        mcp = FastMCP(
            name="formulation-rules",
            instructions="配方规则库：校验候选配方的相容性、安全、成本与法规约束，并检索历史相似配方。",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret, self._settings.required_scope
            ),
        )
        mcp.tool(
            name="validate_formulation",
            description=(
                "校验候选配方的相容性、安全、成本与法规约束，返回规则校验报告与候选配方产物卡片。"
            ),
        )(self._toolbox.validate_formulation)
        mcp.tool(
            name="find_similar_formulations",
            description="按配方组成与工艺参数检索历史相似配方，返回相似度与匹配理由。",
        )(self._toolbox.find_similar_formulations)
        return mcp

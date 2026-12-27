from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.contracts import (
    ArtifactPayloadError,
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
)

from templates.application.template.model import (
    InvalidTemplateBody,
    InvalidTemplateQuery,
    TemplateNotFound,
)
from templates.application.template.repository import TemplateRepository
from templates.application.template.use_case import ListTemplates, RenderExperimentPlan
from templates.config import Settings

logger = logging.getLogger(__name__)


class MissingTenantIdentity(ValueError):
    pass


class TemplateToolbox:
    """Tool handlers: validate input, delegate to use cases, always return an envelope."""

    def __init__(self, repository: TemplateRepository) -> None:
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

    async def list_templates(self) -> dict[str, Any]:
        """列出当前租户可用的实验模板（每个模板的最新启用版本）。"""
        try:
            tenant_id = self._tenant_id()
            output = await ListTemplates(self._repository).execute(tenant_id)
        except MissingTenantIdentity as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except InvalidTemplateBody as exc:
            logger.exception("list_templates hit an invalid template body")
            return self._error(
                MCPErrorCode.DATA_MISSING,
                f"实验模板配置无效：{exc}",
                details={"reason": "invalid_template_body"},
            )
        except Exception:
            logger.exception("list_templates failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "实验模板库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    async def render_experiment_plan(
        self, template_id: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """按实验模板与参数渲染实验方案，返回含章节、步骤与物料清单的实验方案产物卡片。"""
        try:
            tenant_id = self._tenant_id()
            output = await RenderExperimentPlan(self._repository).execute(
                tenant_id, template_id, params
            )
        except ArtifactPayloadError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details())
        except (InvalidTemplateQuery, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except TemplateNotFound as exc:
            return self._error(
                MCPErrorCode.NOT_FOUND,
                str(exc),
                details={"template_id": exc.template_id},
            )
        except InvalidTemplateBody as exc:
            logger.exception("render_experiment_plan hit an invalid template body")
            return self._error(
                MCPErrorCode.DATA_MISSING,
                f"实验模板配置无效：{exc}",
                details={"reason": "invalid_template_body"},
            )
        except Exception:
            logger.exception("render_experiment_plan failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "实验模板库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")


class TemplateMcpServer:
    """Builds the FastMCP server exposing the experiment-templates tools."""

    def __init__(self, repository: TemplateRepository, settings: Settings) -> None:
        self._toolbox = TemplateToolbox(repository)
        self._settings = settings

    def build(self) -> FastMCP:
        mcp = FastMCP(
            name="experiment-templates",
            instructions="实验模板库：列出可用实验模板，并按模板与配方参数渲染实验方案（章节、步骤、物料清单）。",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret, self._settings.required_scope
            ),
        )
        mcp.tool(
            name="list_templates",
            description="列出当前租户可用的实验模板（每个模板的最新启用版本）及其参数。",
        )(self._toolbox.list_templates)
        mcp.tool(
            name="render_experiment_plan",
            description=(
                "按实验模板与参数渲染实验方案，返回含章节、步骤与物料清单的实验方案产物卡片。"
                "template_id 可为模板名（使用最新启用版本）或「模板名@版本」。"
            ),
        )(self._toolbox.render_experiment_plan)
        return mcp

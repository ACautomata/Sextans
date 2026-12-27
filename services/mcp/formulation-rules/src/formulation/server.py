from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.common.mcp_declarations import DeclarativeToolResultMiddleware
from sextans.contracts import (
    ArtifactPayloadError,
    DomainDeclarations,
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
)

from formulation.application.formulation.model import (
    InvalidFormulationQuery,
    InvalidRuleExpression,
)
from formulation.application.formulation.publication import PublicationConflict
from formulation.application.formulation.repository import FormulationRepository
from formulation.application.formulation.use_case import (
    FindSimilarFormulations,
    ValidateAndPublishFormulation,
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
        self._declarations = DomainDeclarations()

    @staticmethod
    def _claims() -> dict[str, Any]:
        access = get_access_token()
        return dict(access.claims or {}) if access is not None else {}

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
        except InvalidFormulationQuery as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details)
        except ArtifactPayloadError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details())
        except MissingTenantIdentity as exc:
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
        return self._declarations.validation(output.model_dump(mode="json")).model_dump(
            mode="json"
        )

    async def validate_and_publish_formulation(
        self,
        components: list[dict[str, Any]],
        operation_id: str,
        process_params: dict[str, Any] | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """对同一输入核验并幂等发布正式候选；失败或无法判定不发布已核验候选。"""
        try:
            claims = self._claims()
            if claims.get("role") == "viewer":
                return self._error(MCPErrorCode.FORBIDDEN, "viewer 不能发布产物")
            tenant_id = self._tenant_id()
            if not operation_id.strip() or len(operation_id) > 200:
                raise InvalidFormulationQuery("operation_id 必须是 1-200 字符")
            output = await ValidateAndPublishFormulation(self._repository).execute(
                tenant_id, operation_id, components, process_params, name
            )
        except PublicationConflict as exc:
            return self._error(
                MCPErrorCode.INVALID_INPUT,
                str(exc),
                details={"category": "idempotency_conflict"},
            )
        except InvalidFormulationQuery as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details)
        except ArtifactPayloadError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details())
        except MissingTenantIdentity as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except InvalidRuleExpression as exc:
            return self._error(MCPErrorCode.DATA_MISSING, str(exc))
        except Exception:
            logger.exception("validate_and_publish_formulation failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "配方规则库暂不可用", retryable=True
            )
        return self._declarations.validation(output.model_dump(mode="json")).model_dump(
            mode="json"
        )

    async def get_validation_report(self, validation_id: str) -> dict[str, Any]:
        """Return the authoritative public report; no client-supplied pass flag is accepted."""
        try:
            tenant_id = self._tenant_id()
            publication = await self._repository.get_validation(tenant_id, UUID(validation_id))
        except (ValueError, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("get_validation_report failed")
            return self._error(MCPErrorCode.UPSTREAM_UNAVAILABLE, "报告暂不可用", retryable=True)
        if publication is None:
            return self._error(MCPErrorCode.NOT_FOUND, "核验报告不存在或不属于当前租户")
        return {
            "ok": True,
            "artifact_card": self._publication_card(publication),
        }

    @staticmethod
    def _publication_card(publication) -> dict[str, Any]:
        if publication.card is not None:
            return publication.card.model_dump(mode="json")
        return {
            "schema_version": "1",
            "artifact_type": publication.report.domain,
            "title": f"探索记录：{publication.report.status.value}",
            "summary": "仅供修正，不是已核验候选",
            "payload": publication.report.input,
            "refs": [],
            "supersedes_artifact_id": None,
            "revision": 1,
            "artifact_id": None,
            "validation": publication.report.model_dump(mode="json"),
            "validation_state": publication.report.artifact_state.value,
        }

    async def find_similar_formulations(self, spec: dict[str, Any]) -> dict[str, Any]:
        """按配方组成与工艺参数检索历史相似配方，返回相似度与匹配理由。"""
        try:
            tenant_id = self._tenant_id()
            output = await FindSimilarFormulations(self._repository).execute(tenant_id, spec)
        except InvalidFormulationQuery as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details)
        except MissingTenantIdentity as exc:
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
        mcp.add_middleware(DeclarativeToolResultMiddleware())
        mcp.tool(
            name="validate_formulation",
            description=(
                "校验候选配方的相容性、安全、成本与法规约束，返回规则校验报告与候选配方产物卡片。"
            ),
        )(self._toolbox.validate_formulation)
        mcp.tool(
            name="validate_and_publish_formulation",
            description=(
                "对同一配方输入执行版本化核验并原子发布；operation_id 由运行时注入。"
                "返回完整范围、输入哈希、规则和实现版本；无覆盖或失败不发布。"
            ),
        )(self._toolbox.validate_and_publish_formulation)
        mcp.tool(
            name="get_validation_report",
            description="读取当前租户的权威公开核验报告。",
        )(self._toolbox.get_validation_report)
        mcp.tool(
            name="find_similar_formulations",
            description="按配方组成与工艺参数检索历史相似配方，返回相似度与匹配理由。",
        )(self._toolbox.find_similar_formulations)
        return mcp

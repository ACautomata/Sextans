from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from pydantic import ValidationError
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.common.mcp_declarations import DeclarativeToolResultMiddleware
from sextans.contracts import (
    ArtifactPayloadError,
    ComputePropertiesInput,
    DomainDeclarations,
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
)

from properties.adapter.chemistry.rdkit import RdkitConformerGenerator
from properties.application.properties.model import InvalidPropertyRequest, RankRequest
from properties.application.properties.publication import (
    InMemoryPublicationRepository,
    PublicationConflict,
)
from properties.application.properties.use_case import ComputeProperties, RankCandidates
from properties.config import Settings

logger = logging.getLogger(__name__)


class PropertiesToolbox:
    """Validate input and delegate all authoritative publication to the domain service."""

    def __init__(self, repository=None, conformer_generator=None) -> None:
        self._repository = repository or InMemoryPublicationRepository()
        self._conformer_generator = conformer_generator or RdkitConformerGenerator()
        self._declarations = DomainDeclarations()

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

    async def compute_properties(
        self,
        smiles: list[str],
        properties: list[str],
        include_conformer: bool = False,
    ) -> dict[str, Any]:
        """按 SMILES 批量计算分子量、HOMO/LUMO、logP 等确定性物性，可选返回 3D 构象坐标。"""
        try:
            request = ComputePropertiesInput(
                smiles=smiles,
                properties=properties,
                include_conformer=include_conformer,
            )
            compute = ComputeProperties(self._conformer_generator)
            output = await asyncio.to_thread(
                compute.execute,
                request.smiles,
                request.properties,
                request.include_conformer,
            )
        except (ValidationError, InvalidPropertyRequest) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, self._message_of(exc))
        except Exception:
            logger.exception("compute_properties failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "物性数据库暂不可用，请稍后重试", retryable=True
            )
        return self._declarations.properties(output.model_dump(mode="json")).model_dump(
            mode="json"
        )

    async def rank_candidates(
        self, candidates: list[dict[str, Any]], criteria: dict[str, Any]
    ) -> dict[str, Any]:
        """按加权指标对候选分子排序，返回排序结果、排序理由与候选分子产物卡片。"""
        try:
            request = RankRequest(candidates, criteria)
            output = RankCandidates().execute(request.candidates, request.criteria)
        except ArtifactPayloadError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details())
        except (ValidationError, InvalidPropertyRequest) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, self._message_of(exc))
        except Exception:
            logger.exception("rank_candidates failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "物性数据库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    @staticmethod
    def _tenant_id() -> str:
        access = get_access_token()
        claims = dict(access.claims or {}) if access is not None else {}
        tenant = claims.get("tenant_id")
        if not tenant:
            raise ValueError("missing tenant identity")
        return str(tenant)

    async def publish_ranked_candidates(
        self, candidates: list[dict[str, Any]], criteria: dict[str, Any], operation_id: str
    ) -> dict[str, Any]:
        """核验同一份分子提案并幂等发布，拒绝未通过和无法判定候选。"""
        try:
            claims = dict(get_access_token().claims or {})
            if claims.get("role") == "viewer":
                return self._error(MCPErrorCode.FORBIDDEN, "viewer 不能发布产物")
            if not operation_id.strip() or len(operation_id) > 200:
                raise InvalidPropertyRequest("operation_id 必须是 1-200 字符")
            request = RankRequest(candidates, criteria)
            output = await RankCandidates().publish(
                self._repository,
                UUID(self._tenant_id()),
                operation_id,
                request.candidates,
                request.criteria,
            )
        except ArtifactPayloadError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details())
        except PublicationConflict as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except (ValidationError, InvalidPropertyRequest, ValueError) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, self._message_of(exc))
        except Exception:
            logger.exception("publish_ranked_candidates failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "物性服务暂不可用", retryable=True
            )
        return self._declarations.validation(output.model_dump(mode="json")).model_dump(
            mode="json"
        )

    async def get_validation_report(self, validation_id: str) -> dict[str, Any]:
        try:
            publication = await self._repository.get_validation(
                UUID(self._tenant_id()), UUID(validation_id)
            )
        except ValueError as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("get_validation_report failed")
            return self._error(MCPErrorCode.UPSTREAM_UNAVAILABLE, "报告暂不可用", retryable=True)
        if publication is None:
            return self._error(MCPErrorCode.NOT_FOUND, "报告不存在或不属于当前租户")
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

    @staticmethod
    def _message_of(exc: Exception) -> str:
        if isinstance(exc, ValidationError):
            first = exc.errors()[0]
            location = ".".join(str(part) for part in first.get("loc", ())) or "参数"
            return f"查询参数不符合要求：{location} {first.get('msg', '')}".strip()
        return str(exc)


class PropertiesMcpServer:
    """Builds the FastMCP server exposing the stateless molecule-properties tools."""

    def __init__(self, settings: Settings, repository=None, conformer_generator=None) -> None:
        self._toolbox = PropertiesToolbox(repository, conformer_generator)
        self._settings = settings

    def build(self) -> FastMCP:
        mcp = FastMCP(
            name="molecule-properties",
            instructions="物性数据库：确定性计算分子物性并按指标排序候选分子。",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret, self._settings.required_scope
            ),
        )
        mcp.add_middleware(DeclarativeToolResultMiddleware())
        mcp.tool(
            name="compute_properties",
            description=(
                "按 SMILES 批量计算分子量、HOMO/LUMO、logP、TPSA 等确定性物性；"
                "include_conformer 为 true 时同时返回确定性 3D 构象坐标。"
            ),
        )(self._toolbox.compute_properties)
        mcp.tool(
            name="publish_ranked_candidates",
            description="对同一份分子候选输入核验并幂等发布，operation_id 由运行时注入。",
        )(self._toolbox.publish_ranked_candidates)
        mcp.tool(
            name="get_validation_report",
            description="读取当前租户的权威分子核验报告。",
        )(self._toolbox.get_validation_report)
        mcp.tool(
            name="rank_candidates",
            description="按加权指标对候选分子排序，返回排序结果、排序理由与候选分子产物卡片。",
        )(self._toolbox.rank_candidates)
        mcp._sextans_toolbox = self._toolbox
        return mcp

    def set_repository(self, repository) -> None:
        self._toolbox._repository = repository

from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP
from pydantic import ValidationError
from sextans_common.mcp_auth import InternalJwtVerifier
from sextans_contracts import (
    ComputePropertiesInput,
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
    RankCandidatesInput,
)

from properties.application.properties.model import InvalidPropertyRequest
from properties.application.properties.use_case import ComputeProperties, RankCandidates
from properties.config import Settings

logger = logging.getLogger(__name__)


class PropertiesToolbox:
    """Stateless tool handlers: validate input, run deterministic use cases, return envelopes."""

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
        self, smiles: list[str], properties: list[str]
    ) -> dict[str, Any]:
        """按 SMILES 批量计算分子量、HOMO/LUMO、logP 等确定性物性。"""
        try:
            request = ComputePropertiesInput(smiles=smiles, properties=properties)
            output = ComputeProperties().execute(request.smiles, request.properties)
        except (ValidationError, InvalidPropertyRequest) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, self._message_of(exc))
        except Exception:
            logger.exception("compute_properties failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "物性数据库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    async def rank_candidates(
        self, candidates: list[dict[str, Any]], criteria: dict[str, Any]
    ) -> dict[str, Any]:
        """按加权指标对候选分子排序，返回排序结果、排序理由与候选分子产物卡片。"""
        try:
            request = RankCandidatesInput(candidates=candidates, criteria=criteria)
            output = RankCandidates().execute(request.candidates, request.criteria)
        except (ValidationError, InvalidPropertyRequest) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, self._message_of(exc))
        except Exception:
            logger.exception("rank_candidates failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "物性数据库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    @staticmethod
    def _message_of(exc: Exception) -> str:
        if isinstance(exc, ValidationError):
            first = exc.errors()[0]
            location = ".".join(str(part) for part in first.get("loc", ())) or "参数"
            return f"查询参数不符合要求：{location} {first.get('msg', '')}".strip()
        return str(exc)


class PropertiesMcpServer:
    """Builds the FastMCP server exposing the stateless molecule-properties tools."""

    def __init__(self, settings: Settings) -> None:
        self._toolbox = PropertiesToolbox()
        self._settings = settings

    def build(self) -> FastMCP:
        mcp = FastMCP(
            name="molecule-properties",
            instructions="物性数据库：确定性计算分子物性并按指标排序候选分子。",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret, self._settings.required_scope
            ),
        )
        mcp.tool(
            name="compute_properties",
            description="按 SMILES 批量计算分子量、HOMO/LUMO、logP、TPSA 等确定性物性。",
        )(self._toolbox.compute_properties)
        mcp.tool(
            name="rank_candidates",
            description="按加权指标对候选分子排序，返回排序结果、排序理由与候选分子产物卡片。",
        )(self._toolbox.rank_candidates)
        return mcp

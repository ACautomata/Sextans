from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.contracts import MCPError, MCPErrorCode, MCPErrorEnvelope

from compound.adapter.importers.source import FileCompoundReader
from compound.application.compound.model import (
    CompoundNotFound,
    InvalidCompoundQuery,
)
from compound.application.compound.repository import CompoundRepository
from compound.application.compound.source import InvalidCompoundSource
from compound.application.compound.use_case import (
    GetCompound,
    ImportCompounds,
    SearchCompounds,
)
from compound.config import Settings

logger = logging.getLogger(__name__)


class MissingTenantIdentity(ValueError):
    pass


class CompoundToolbox:
    """Tool handlers: validate input, delegate to use cases, always return an envelope."""

    def __init__(self, repository: CompoundRepository) -> None:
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

    async def search_compounds(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
        top_k: int = 10,
    ) -> dict[str, Any]:
        """按名称、CAS 号、SMILES、分子式或编号检索化合物库。"""
        try:
            tenant_id = self._tenant_id()
            output = await SearchCompounds(self._repository).execute(
                tenant_id, query, filters, top_k
            )
        except (InvalidCompoundQuery, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("search_compounds failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "化合物库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    async def get_compound(self, compound_id: str) -> dict[str, Any]:
        """按化合物编号读取化合物详情。"""
        try:
            tenant_id = self._tenant_id()
            output = await GetCompound(self._repository).execute(tenant_id, compound_id)
        except (InvalidCompoundQuery, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except CompoundNotFound as exc:
            return self._error(
                MCPErrorCode.NOT_FOUND,
                "未找到该化合物",
                details={"compound_id": exc.compound_id},
            )
        except Exception:
            logger.exception("get_compound failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "化合物库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    async def import_compounds(
        self, source: str, format: str | None = None
    ) -> dict[str, Any]:
        """从 CSV 或 Excel 文件导入化合物到当前租户的化合物库。"""
        try:
            tenant_id = self._tenant_id()
            output = await ImportCompounds(self._repository, FileCompoundReader()).execute(
                tenant_id, source, format
            )
        except (InvalidCompoundQuery, InvalidCompoundSource, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("import_compounds failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "化合物库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")


class CompoundMcpServer:
    """Builds the FastMCP server exposing the compound-library tools."""

    def __init__(self, repository: CompoundRepository, settings: Settings) -> None:
        self._toolbox = CompoundToolbox(repository)
        self._settings = settings

    def build(self) -> FastMCP:
        mcp = FastMCP(
            name="compound-library",
            instructions="化合物库：检索、读取与导入化合物信息。",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret, self._settings.required_scope
            ),
        )
        mcp.tool(
            name="search_compounds",
            description=(
                "按名称、CAS 号、SMILES、分子式或编号检索化合物库，可按分子量与性质范围过滤。"
            ),
        )(self._toolbox.search_compounds)
        mcp.tool(
            name="get_compound",
            description="按化合物编号读取化合物详情。",
        )(self._toolbox.get_compound)
        mcp.tool(
            name="import_compounds",
            description="从 CSV 或 Excel 文件导入化合物到当前租户的化合物库。",
        )(self._toolbox.import_compounds)
        return mcp

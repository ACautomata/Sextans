from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.contracts import MCPError, MCPErrorCode, MCPErrorEnvelope

from knowledge.application.knowledge.model import (
    InvalidKnowledgeQuery,
    PassageNotFound,
)
from knowledge.application.knowledge.repository import KnowledgeRepository
from knowledge.application.knowledge.retriever import RetrievalEngine
from knowledge.application.knowledge.use_case import (
    FetchPassage,
    ListCorpora,
    SearchKnowledge,
)
from knowledge.config import Settings

logger = logging.getLogger(__name__)


class MissingTenantIdentity(ValueError):
    pass


class KnowledgeToolbox:
    """Tool handlers: validate input, delegate to use cases, always return an envelope."""

    def __init__(self, repository: KnowledgeRepository, engine: RetrievalEngine) -> None:
        self._repository = repository
        self._engine = engine

    @staticmethod
    def _identity() -> tuple[UUID, str | None]:
        access = get_access_token()
        claims = dict(access.claims or {}) if access is not None else {}
        tenant = claims.get("tenant_id")
        if not tenant:
            raise MissingTenantIdentity("missing tenant_id claim")
        role = claims.get("role")
        return UUID(str(tenant)), str(role) if role else None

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
                code=code, message=message, retryable=retryable, details=details or {}
            )
        )
        return envelope.model_dump(mode="json")

    async def list_corpora(self) -> dict[str, Any]:
        """列出当前租户可访问的语料库（按角色过滤受限语料库）。"""
        try:
            tenant_id, role = self._identity()
            output = await ListCorpora(self._repository).execute(tenant_id, role)
        except MissingTenantIdentity as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("list_corpora failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "知识库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    async def search_knowledge(
        self,
        query: str,
        corpus_ids: list[str] | None = None,
        source_types: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        top_k: int = 8,
    ) -> dict[str, Any]:
        """检索知识库并返回可追溯到原文位置（页码/章节）的文献依据。"""
        try:
            tenant_id, role = self._identity()
            output = await SearchKnowledge(self._repository, self._engine).execute(
                tenant_id, role, query, corpus_ids, source_types, filters, top_k
            )
        except (InvalidKnowledgeQuery, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except Exception:
            logger.exception("search_knowledge failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "知识库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")

    async def fetch_passage(self, passage_id: str) -> dict[str, Any]:
        """按文献片段编号读取完整片段内容与原文位置。"""
        try:
            tenant_id, role = self._identity()
            output = await FetchPassage(self._repository).execute(tenant_id, role, passage_id)
        except (InvalidKnowledgeQuery, MissingTenantIdentity) as exc:
            return self._error(MCPErrorCode.INVALID_INPUT, str(exc))
        except PassageNotFound as exc:
            return self._error(
                MCPErrorCode.NOT_FOUND,
                "未找到该文献片段",
                details={"passage_id": exc.passage_id},
            )
        except Exception:
            logger.exception("fetch_passage failed")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE, "知识库暂不可用，请稍后重试", retryable=True
            )
        return output.model_dump(mode="json")


class KnowledgeMcpServer:
    """Builds the FastMCP server exposing the knowledge-library tools."""

    def __init__(
        self, repository: KnowledgeRepository, engine: RetrievalEngine, settings: Settings
    ) -> None:
        self._toolbox = KnowledgeToolbox(repository, engine)
        self._settings = settings

    def build(self) -> FastMCP:
        mcp = FastMCP(
            name="knowledge",
            instructions="知识库：列出语料库、检索文献/专利/内部报告并读取原文片段。",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret, self._settings.server.required_scope
            ),
        )
        mcp.tool(
            name="list_corpora",
            description="列出当前租户可访问的语料库及其文档数量。",
        )(self._toolbox.list_corpora)
        mcp.tool(
            name="search_knowledge",
            description=(
                "检索知识库（文献、专利、内部报告），返回带原文位置（页码/章节）与摘录的文献依据。"
            ),
        )(self._toolbox.search_knowledge)
        mcp.tool(
            name="fetch_passage",
            description="按文献片段编号读取完整片段内容与原文位置。",
        )(self._toolbox.fetch_passage)
        return mcp

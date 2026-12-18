from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from sextans_common import Uuid7
from sextans_llm_provider import LLMProvider, ModelPurpose
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from knowledge.adapter.db.postgres import PostgresKnowledgeRepository
from knowledge.adapter.embedding.provider import ProviderEmbedder
from knowledge.adapter.llm.rewriter import LlmQueryRewriter
from knowledge.application.knowledge.embedding import TextEmbedder
from knowledge.application.knowledge.repository import RepositoryHandle
from knowledge.application.knowledge.retriever import (
    QueryRewriter,
    RetrievalEngine,
    RetrievalOptions,
    RRFFusion,
)
from knowledge.config import Settings
from knowledge.server import KnowledgeMcpServer


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Aligns request_id semantics with the control plane and runtime."""

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(Uuid7.new())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


class KnowledgeApplication:
    """Owns the knowledge MCP server, repository lifecycle and health routes."""

    def __init__(
        self,
        settings: Settings,
        repository: Any | None = None,
        embedder: TextEmbedder | None = None,
        rewriter: QueryRewriter | None = None,
        llm_provider: LLMProvider | None = None,
    ) -> None:
        self._settings = settings
        self._owns_repository = repository is None
        self._handle = RepositoryHandle(repository)
        self._owns_llm_provider = llm_provider is None
        self._llm_provider: LLMProvider | None = llm_provider
        if embedder is None or rewriter is None:
            provider = self._llm_provider or LLMProvider.from_settings(settings.llm)
            self._llm_provider = provider
            if embedder is None:
                embedder = ProviderEmbedder(
                    provider.embedding_model(ModelPurpose.EMBEDDING)
                )
            if rewriter is None:
                rewriter = LlmQueryRewriter(
                    provider.chat_model(ModelPurpose.KNOWLEDGE_SEARCH)
                )
        engine = RetrievalEngine(
            self._handle,
            embedder,
            RRFFusion(),
            rewriter=rewriter,
            options=RetrievalOptions(
                low_confidence_threshold=settings.retrieval.low_confidence_threshold,
                candidate_limit=settings.retrieval.candidate_limit,
                vector_min_similarity=settings.retrieval.vector_min_similarity,
                max_fallback_rounds=settings.retrieval.fallback_max_rounds,
                fallback_budget_seconds=settings.retrieval.fallback_budget_seconds,
                fallback_enabled=settings.retrieval.fallback_enabled,
            ),
        )
        self._mcp = KnowledgeMcpServer(self._handle, engine, settings).build()
        self._mcp_app = self._mcp.http_app(path="/mcp")
        self.app = Starlette(
            routes=[
                Route("/healthz", self.healthz, methods=["GET"]),
                Route("/readyz", self.readyz, methods=["GET"]),
                Mount("/", app=self._mcp_app),
            ],
            middleware=[Middleware(RequestIdMiddleware)],
            lifespan=self.lifespan,
        )

    @asynccontextmanager
    async def lifespan(self, app: Starlette):
        if self._owns_repository:
            repository = await PostgresKnowledgeRepository.connect(self._settings.conninfo())
            self._handle.set(repository)
        try:
            async with self._mcp_app.lifespan(self._mcp_app):
                yield
        finally:
            if self._owns_repository and self._handle.initialized:
                await self._handle.current.close()
                self._handle.clear()
            if self._owns_llm_provider and self._llm_provider is not None:
                await self._llm_provider.aclose()

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        try:
            healthy = await self._handle.ping()
        except Exception:
            healthy = False
        body = {
            "status": "ok" if healthy else "degraded",
            "checks": {"postgres": "ok" if healthy else "error"},
        }
        return JSONResponse(body, status_code=200 if healthy else 503)


app = KnowledgeApplication(Settings.from_env()).app

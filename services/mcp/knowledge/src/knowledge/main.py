from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from sextans.common import LoggingSetup, RequestIdMiddleware, ServiceMetrics
from sextans.llm.provider import LLMProvider, ModelPurpose
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from knowledge.adapter.db.postgres import PostgresKnowledgeRepository
from knowledge.adapter.embedding.provider import ProviderEmbedder
from knowledge.adapter.http.internal_api import KnowledgeInternalApi
from knowledge.adapter.llm.rewriter import LlmQueryRewriter
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.minio import MinioObjectStore, MinioReadinessProbe
from knowledge.application.knowledge.embedding import TextEmbedder
from knowledge.application.knowledge.ingestion import IngestionCollaborators
from knowledge.application.knowledge.object_store import ObjectStore
from knowledge.application.knowledge.parser import ParserRegistry
from knowledge.application.knowledge.repository import RepositoryHandle
from knowledge.application.knowledge.retriever import (
    QueryRewriter,
    RetrievalEngine,
    RetrievalOptions,
    RRFFusion,
)
from knowledge.config import Settings
from knowledge.server import KnowledgeMcpServer

LoggingSetup.configure_from_env("knowledge")


class KnowledgeApplication:
    """Owns the knowledge MCP server, repository lifecycle and health routes."""

    def __init__(
        self,
        settings: Settings,
        repository: Any | None = None,
        embedder: TextEmbedder | None = None,
        rewriter: QueryRewriter | None = None,
        llm_provider: LLMProvider | None = None,
        minio_probe: Callable[[], bool] | None = None,
        object_store: ObjectStore | None = None,
        parser_registry: ParserRegistry | None = None,
    ) -> None:
        self._settings = settings
        self._minio_probe = minio_probe
        storage = settings.storage
        resolved_store = (
            object_store
            if object_store is not None
            else MinioObjectStore(
                storage.minio_endpoint,
                storage.minio_access_key,
                storage.minio_secret_key,
                storage.minio_bucket,
                storage.minio_secure,
            )
        )
        resolved_parsers = (
            parser_registry
            if parser_registry is not None
            else KnowledgeParserRegistry.create()
        )
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "knowledge"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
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
        self._collaborators = IngestionCollaborators(
            object_store=resolved_store,
            parser_registry=resolved_parsers,
            embedder=embedder,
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
        mcp = KnowledgeMcpServer(self._handle, engine, settings).build()
        self._mcp_app = mcp.http_app(path="/mcp")
        internal_api = KnowledgeInternalApi(
            self._handle,
            settings,
            self._collaborators,
        )
        self.app = Starlette(
            routes=[
                *internal_api.routes(),
                Route("/healthz", self.healthz, methods=["GET"]),
                Route("/readyz", self.readyz, methods=["GET"]),
                Route("/metrics", self.metrics, methods=["GET"]),
                Mount("/", app=self._mcp_app),
            ],
            middleware=[Middleware(RequestIdMiddleware, metrics=self._metrics)],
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

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        checks: dict[str, str] = {}
        try:
            postgres_ok = await self._handle.ping()
        except Exception:
            postgres_ok = False
        checks["postgres"] = "ok" if postgres_ok else "error"
        if self._minio_probe is not None:
            try:
                minio_ok = bool(self._minio_probe())
            except Exception:
                minio_ok = False
            checks["minio"] = "ok" if minio_ok else "error"
        healthy = all(value == "ok" for value in checks.values())
        body = {
            "status": "ok" if healthy else "degraded",
            "checks": checks,
        }
        return JSONResponse(body, status_code=200 if healthy else 503)


_SETTINGS = Settings.from_env()
app = KnowledgeApplication(
    _SETTINGS,
    minio_probe=MinioReadinessProbe(
        _SETTINGS.storage.minio_endpoint,
        _SETTINGS.storage.minio_access_key,
        _SETTINGS.storage.minio_secret_key,
        _SETTINGS.storage.minio_bucket,
        _SETTINGS.storage.minio_secure,
    ),
).app

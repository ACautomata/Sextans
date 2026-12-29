from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from sextans.common import InternalToken, LoggingSetup, RequestIdMiddleware, ServiceMetrics
from sextans.common.search import CjkBigramTokenizer
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from memory.adapter.db.archive import PostgresArchiveSearchRepository
from memory.adapter.db.index import PostgresMemoryIndexRepository, PostgresRawReferenceRepository
from memory.adapter.db.postgres import PostgresHotNoteRepository, PostgresTaskAccessRepository
from memory.adapter.http.raw_archive import ControlPlaneRawReader
from memory.adapter.sql.archive import PostgresArchiveSqlQuery
from memory.adapter.sql.postgres import PostgresMemoryQuery
from memory.application.archive.model import ArchiveResultProjector, ArchiveScopePolicy
from memory.application.archive.use_case import QueryCanonicalArchive, SessionArchiveRetrieval
from memory.application.hotnote.repository import RepositoryHandle
from memory.application.index.access import MemoryAuthorization
from memory.application.index.query import QueryMemoryIndex
from memory.application.index.raw import ReadIndexedRawRecord
from memory.application.index.use_case import MemoryIndexUseCase
from memory.config import Settings
from memory.metrics import ArchiveRetrievalMetrics
from memory.server import MemoryMcpServer


class InternalTokenIssuer:
    def __init__(self, secret: str) -> None:
        self._secret = secret

    def issue(self, identity, session_id) -> str:
        return InternalToken.issue(
            secret=self._secret,
            tenant_id=str(identity.tenant_id),
            user_id=str(identity.user_id),
            session_id=str(session_id),
            request_id="memory-raw-read",
            scope="raw_archive:read",
            role=identity.role,
            actor_kind=identity.actor_kind,
            actor_id=identity.actor_id,
            teammate_id=str(identity.teammate_id) if identity.teammate_id else None,
        )


LoggingSetup.configure_from_env("memory")


class MemoryApplication:
    def __init__(
        self,
        settings: Settings,
        repository: Any | None = None,
        access: Any | None = None,
    ) -> None:
        self._settings = settings
        self._metrics = ServiceMetrics(
            service=os.environ.get("SERVICE_NAME", "memory"),
            version=os.environ.get("SEXTANS_VERSION", "0.1.0"),
        )
        self._owns_repository = repository is None
        self._handle = RepositoryHandle(repository)
        self._access = access or PostgresTaskAccessRepository(self._handle)
        self._server = MemoryMcpServer(self._handle, self._access, settings)
        server = self._server
        self._mcp = server.build()
        self._mcp_app = self._mcp.http_app(path="/mcp")
        self.app = Starlette(
            routes=[
                Route("/healthz", self.healthz, methods=["GET"]),
                Route("/readyz", self.readyz, methods=["GET"]),
                Route("/metrics", self.metrics, methods=["GET"]),
                Mount("/", app=self._mcp_app),
            ],
            middleware=[Middleware(RequestIdMiddleware, metrics=self._metrics)],
            lifespan=self.lifespan,
        )

    def bind_archive(self, archive) -> None:
        self._server.bind_archive(archive)

    def bind_archive_query(self, archive_query) -> None:
        self._server.bind_archive_query(archive_query)

    def _bind_postgres(self, repository) -> None:
        authorization = MemoryAuthorization()
        indexes = MemoryIndexUseCase(
            PostgresMemoryIndexRepository(self._handle),
            self._access,
            PostgresRawReferenceRepository(self._handle),
            authorization,
        )
        query = QueryMemoryIndex(PostgresMemoryQuery(self._handle), self._access, authorization)
        raw = ReadIndexedRawRecord(
            indexes._repository,
            ControlPlaneRawReader(
                self._settings.control_plane_url,
                InternalTokenIssuer(self._settings.internal_jwt_secret).issue,
            ),
            self._access,
            authorization,
        )
        self._server.bind_indexes(indexes, query, raw)
        retrieval_metrics = ArchiveRetrievalMetrics(
            self._metrics.registry, self._settings.archive_search_mode
        )
        archive = SessionArchiveRetrieval(
            PostgresArchiveSearchRepository(
                self._handle, mode=self._settings.archive_search_mode
            ),
            self._access,
            ArchiveScopePolicy(authorization),
            ArchiveResultProjector(CjkBigramTokenizer()),
            metrics=retrieval_metrics,
            search_mode=self._settings.archive_search_mode,
        )
        self._server.bind_archive(archive)
        archive_sql = QueryCanonicalArchive(
            PostgresArchiveSqlQuery(self._handle),
            self._access,
            ArchiveScopePolicy(authorization),
            metrics=retrieval_metrics,
        )
        self._server.bind_archive_query(archive_sql)

    @asynccontextmanager
    async def lifespan(self, app: Starlette):
        if self._owns_repository:
            repository = await PostgresHotNoteRepository.connect(self._settings.conninfo())
            self._handle.set(repository)
            self._bind_postgres(repository)
        try:
            async with self._mcp_app.lifespan(self._mcp_app):
                yield
        finally:
            if self._owns_repository and self._handle.initialized:
                await self._handle.current_repository.close()
                self._handle.clear()

    async def healthz(self, request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        try:
            healthy = await self._handle.ping()
        except Exception:
            healthy = False
        return JSONResponse(
            {
                "status": "ok" if healthy else "degraded",
                "checks": {"postgres": "ok" if healthy else "error"},
            },
            status_code=200 if healthy else 503,
        )

    async def metrics(self, request: Request) -> Response:
        return Response(self._metrics.render(), media_type=self._metrics.content_type)


app = MemoryApplication(Settings.from_env()).app

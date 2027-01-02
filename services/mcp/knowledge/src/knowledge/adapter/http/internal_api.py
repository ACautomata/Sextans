from __future__ import annotations

import base64
import binascii
import logging
from typing import Any
from uuid import UUID

from sextans.contracts import CorpusVisibility, ErrorCode
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from knowledge.adapter.http.internal_auth import InternalApiFailure, InternalScopeVerifier
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    ArchiveDocument,
    IngestDocument,
    RetryFailedDocument,
)
from knowledge.application.knowledge.ingestion import (
    CorpusRequest,
    IncomingDocument,
    IngestionCollaborators,
    ListAdminCorpora,
    ListCorpusDocuments,
    RegisterDocuments,
    RegisteredDocument,
)
from knowledge.application.knowledge.model import (
    Corpus,
    CorpusNotFound,
    Document,
    DocumentNotFound,
    DocumentNotRetryable,
    InvalidKnowledgeSource,
)
from knowledge.application.knowledge.repository import KnowledgeRepository
from knowledge.config import Settings

logger = logging.getLogger(__name__)


class InternalDocumentPayloadReader:
    """Validates the JSON payload of the internal ingestion endpoint into domain inputs."""

    def corpus(self, raw: Any) -> CorpusRequest:
        if not isinstance(raw, dict):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "缺少语料库信息")
        corpus_id: UUID | None = None
        raw_id = raw.get("corpus_id")
        if raw_id not in (None, ""):
            try:
                corpus_id = UUID(str(raw_id))
            except ValueError as exc:
                raise InternalApiFailure(
                    400, ErrorCode.INVALID_INPUT, "语料库编号无效"
                ) from exc
        name = raw.get("name")
        if name is not None and not isinstance(name, str):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "语料库名称必须是字符串")
        try:
            visibility = CorpusVisibility(
                str(raw.get("visibility", CorpusVisibility.TENANT.value))
            )
        except ValueError as exc:
            raise InternalApiFailure(
                400, ErrorCode.INVALID_INPUT, "语料库可见性无效"
            ) from exc
        roles_raw = raw.get("allowed_roles") or ()
        if not isinstance(roles_raw, (list, tuple)) or not all(
            isinstance(role, str) for role in roles_raw
        ):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "允许角色必须是字符串列表")
        return CorpusRequest(
            corpus_id=corpus_id,
            name=name,
            visibility=visibility,
            allowed_roles=tuple(roles_raw),
        )

    def documents(self, raw: Any) -> tuple[IncomingDocument, ...]:
        if not isinstance(raw, list) or not raw:
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "至少需要一份文档")
        documents: list[IncomingDocument] = []
        for item in raw:
            documents.append(self._document(item))
        return tuple(documents)

    def _document(self, raw: Any) -> IncomingDocument:
        if not isinstance(raw, dict):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "文档格式无效")
        filename = raw.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "文件名不能为空")
        encoded = raw.get("content_base64")
        if not isinstance(encoded, str):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "缺少文档内容")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InternalApiFailure(
                400, ErrorCode.INVALID_INPUT, "文档内容不是有效的 base64 编码"
            ) from exc
        title = raw.get("title")
        if title is not None and not isinstance(title, str):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "文档标题必须是字符串")
        metadata = raw.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "文档元数据必须是对象")
        return IncomingDocument(
            filename=filename,
            content=content,
            title=title or None,
            metadata=dict(metadata),
        )


class KnowledgeInternalApi:
    """Internal HTTP surface the control plane uses to ingest and inspect documents.

    Every route authenticates with an internal JWT carrying the ``knowledge:ingest``
    scope; the tenant is taken from the token claims, never from the request body.
    """

    def __init__(
        self,
        repository: KnowledgeRepository,
        settings: Settings,
        collaborators: IngestionCollaborators,
    ) -> None:
        self._verifier = InternalScopeVerifier(
            settings.internal_jwt_secret, settings.server.ingest_scope
        )
        self._reader = InternalDocumentPayloadReader()
        ingest = IngestDocument(
            repository,
            collaborators.object_store,
            collaborators.parser_registry,
            Chunker(),
            collaborators.embedder,
        )
        self._register = RegisterDocuments(
            ingest, repository, collaborators.parser_registry
        )
        self._corpora = ListAdminCorpora(repository)
        self._documents = ListCorpusDocuments(repository)
        self._retry = RetryFailedDocument(repository)
        self._archive = ArchiveDocument(repository)
        self._repository = repository

    def routes(self) -> list[Route]:
        return [
            Route("/internal/corpora", self.list_corpora, methods=["GET"]),
            Route("/internal/documents", self.list_documents, methods=["GET"]),
            Route("/internal/documents", self.register_documents, methods=["POST"]),
            Route(
                "/internal/documents/{document_id}/retry",
                self.retry_document,
                methods=["POST"],
            ),
            Route(
                "/internal/documents/{document_id}/unpublish",
                self.unpublish_document,
                methods=["POST"],
            ),
        ]

    async def list_corpora(self, request: Request) -> Response:
        try:
            tenant_id = self._verifier.tenant_of(request.headers.get("authorization"))
            corpora = await self._corpora.execute(tenant_id)
        except InternalApiFailure as failure:
            return self._failure(failure)
        except Exception:
            logger.exception("internal list_corpora failed")
            return self._unavailable()
        return JSONResponse({"corpora": [self._corpus_payload(item) for item in corpora]})

    async def list_documents(self, request: Request) -> Response:
        try:
            tenant_id = self._verifier.tenant_of(request.headers.get("authorization"))
            corpus_id = self._corpus_id(request.query_params.get("corpus_id"))
        except InternalApiFailure as failure:
            return self._failure(failure)
        try:
            documents = await self._documents.execute(tenant_id, corpus_id)
        except CorpusNotFound as error:
            return self._error(404, ErrorCode.NOT_FOUND, error.message)
        except Exception:
            logger.exception("internal list_documents failed")
            return self._unavailable()
        return JSONResponse({"documents": [self._document_payload(item) for item in documents]})

    async def register_documents(self, request: Request) -> Response:
        try:
            tenant_id = self._verifier.tenant_of(request.headers.get("authorization"))
            body = await self._json_body(request)
            corpus_request = self._reader.corpus(body.get("corpus"))
            documents = self._reader.documents(body.get("documents"))
            receipt = await self._register.execute(tenant_id, corpus_request, documents)
        except InternalApiFailure as failure:
            return self._failure(failure)
        except CorpusNotFound as error:
            return self._error(404, ErrorCode.NOT_FOUND, error.message)
        except InvalidKnowledgeSource as error:
            return self._error(400, ErrorCode.INVALID_INPUT, error.message)
        except Exception:
            logger.exception("internal register_documents failed")
            return self._unavailable()
        return JSONResponse(
            {
                "corpus": self._corpus_payload(receipt.corpus),
                "documents": [
                    self._registered_payload(item) for item in receipt.documents
                ],
            }
        )

    async def retry_document(self, request: Request) -> Response:
        try:
            tenant_id = self._verifier.tenant_of(request.headers.get("authorization"))
            document_id = self._document_id(request.path_params.get("document_id"))
            document = await self._retry.execute(tenant_id, document_id)
        except InternalApiFailure as failure:
            return self._failure(failure)
        except DocumentNotFound as error:
            return self._error(404, ErrorCode.NOT_FOUND, error.message)
        except DocumentNotRetryable as error:
            return self._error(409, ErrorCode.CONFLICT, error.message)
        except Exception:
            logger.exception("internal retry_document failed")
            return self._unavailable()
        return JSONResponse({"document": self._document_payload(document)})

    async def unpublish_document(self, request: Request) -> Response:
        try:
            tenant_id = self._verifier.tenant_of(request.headers.get("authorization"))
            document_id = self._document_id(request.path_params.get("document_id"))
            await self._archive.execute(tenant_id, document_id=document_id)
            document = await self._repository.get_document(tenant_id, document_id)
        except InternalApiFailure as failure:
            return self._failure(failure)
        except DocumentNotFound as error:
            return self._error(404, ErrorCode.NOT_FOUND, error.message)
        except InvalidKnowledgeSource as error:
            return self._error(400, ErrorCode.INVALID_INPUT, error.message)
        except Exception:
            logger.exception("internal unpublish_document failed")
            return self._unavailable()
        if document is None:
            return self._error(404, ErrorCode.NOT_FOUND, "未找到该文档")
        return JSONResponse({"document": self._document_payload(document)})

    async def _json_body(self, request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError as exc:
            raise InternalApiFailure(
                400, ErrorCode.INVALID_INPUT, "请求体不是有效的 JSON"
            ) from exc
        if not isinstance(body, dict):
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "请求体必须是 JSON 对象")
        return body

    def _corpus_id(self, raw: str | None) -> UUID:
        if not raw:
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "缺少语料库编号")
        try:
            return UUID(raw)
        except ValueError as exc:
            raise InternalApiFailure(
                400, ErrorCode.INVALID_INPUT, "语料库编号无效"
            ) from exc

    def _document_id(self, raw: str | None) -> UUID:
        if not raw:
            raise InternalApiFailure(400, ErrorCode.INVALID_INPUT, "缺少文档编号")
        try:
            return UUID(raw)
        except ValueError as exc:
            raise InternalApiFailure(
                400, ErrorCode.INVALID_INPUT, "文档编号无效"
            ) from exc

    def _corpus_payload(self, corpus: Corpus) -> dict[str, Any]:
        return corpus.to_record().model_dump(mode="json")

    def _document_payload(self, document: Document) -> dict[str, Any]:
        return {
            "document_id": str(document.id),
            "corpus_id": str(document.corpus_id),
            "title": document.title,
            "filename": str(document.metadata.get("filename") or document.title),
            "archive_path": document.metadata.get("archive_path"),
            "archive_filename": document.metadata.get("archive_filename"),
            "status": document.status,
            "error": document.metadata.get("error"),
            "version": document.version,
            "created_at": document.created_at.isoformat() if document.created_at else None,
            "updated_at": document.updated_at.isoformat() if document.updated_at else None,
        }

    def _registered_payload(self, registered: RegisteredDocument) -> dict[str, Any]:
        document = registered.document
        return {
            "document_id": str(document.id),
            "title": document.title,
            "filename": str(document.metadata.get("filename") or document.title),
            "status": registered.status,
            "reason": registered.reason,
            "version": document.version,
        }

    def _error(self, status_code: int, code: ErrorCode, message: str) -> JSONResponse:
        return JSONResponse(
            {"code": code.value, "message": message}, status_code=status_code
        )

    def _failure(self, failure: InternalApiFailure) -> JSONResponse:
        return self._error(failure.status_code, failure.code, failure.message)

    def _unavailable(self) -> JSONResponse:
        return self._error(503, ErrorCode.UPSTREAM_UNAVAILABLE, "知识库暂不可用，请稍后重试")

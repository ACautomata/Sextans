from __future__ import annotations

import base64
import logging
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from application.ingestion.model import (
    CorpusNotFound,
    CorpusSelection,
    CorpusSummary,
    DocumentIngestionError,
    DocumentNotFound,
    DocumentStateConflict,
    DocumentSummary,
    DocumentUpload,
    IngestionReceipt,
    InvalidEnterpriseDocument,
    KnowledgeIngestionUnavailable,
    RegisteredDocument,
)
from django.conf import settings
from sextans.common import InternalToken

logger = logging.getLogger(__name__)


class HttpKnowledgeIngestionGateway:
    """Calls the knowledge service internal HTTP API with an internal JWT (knowledge:ingest)."""

    def __init__(
        self,
        base_url: str | None = None,
        secret: str | None = None,
        scope: str | None = None,
        client: httpx.Client | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._base_url = (base_url or settings.KNOWLEDGE_INTERNAL_URL).rstrip("/")
        self._secret = secret or settings.INTERNAL_JWT_SECRET
        self._scope = scope or settings.KNOWLEDGE_INGEST_SCOPE
        self._client = client if client is not None else httpx.Client(timeout=timeout)

    def close(self) -> None:
        self._client.close()

    def list_corpora(
        self, tenant_id: UUID, *, request_id: str, actor_id: UUID
    ) -> list[CorpusSummary]:
        payload = self._request(
            "GET",
            "/internal/corpora",
            tenant_id=tenant_id,
            request_id=request_id,
            actor_id=actor_id,
        )
        return [self._corpus(item) for item in self._list(payload, "corpora")]

    def list_documents(
        self,
        tenant_id: UUID,
        corpus_id: UUID,
        *,
        request_id: str,
        actor_id: UUID,
    ) -> list[DocumentSummary]:
        payload = self._request(
            "GET",
            "/internal/documents",
            tenant_id=tenant_id,
            request_id=request_id,
            actor_id=actor_id,
            params={"corpus_id": str(corpus_id)},
        )
        return [self._document(item) for item in self._list(payload, "documents")]

    def register_documents(
        self,
        tenant_id: UUID,
        corpus: CorpusSelection,
        documents: tuple[DocumentUpload, ...],
        *,
        request_id: str,
        actor_id: UUID,
    ) -> IngestionReceipt:
        payload = self._request(
            "POST",
            "/internal/documents",
            tenant_id=tenant_id,
            request_id=request_id,
            actor_id=actor_id,
            json={
                "corpus": self._corpus_request(corpus),
                "documents": [
                    {
                        "filename": document.filename,
                        "title": document.title,
                        "content_base64": base64.b64encode(document.content).decode("ascii"),
                        "metadata": dict(document.metadata),
                    }
                    for document in documents
                ],
            },
        )
        return IngestionReceipt(
            corpus=self._corpus(self._mapping(payload.get("corpus"))),
            documents=tuple(
                self._registered(item) for item in self._list(payload, "documents")
            ),
        )

    def retry_document(
        self, tenant_id: UUID, document_id: UUID, *, request_id: str, actor_id: UUID
    ) -> DocumentSummary:
        payload = self._request(
            "POST",
            f"/internal/documents/{document_id}/retry",
            tenant_id=tenant_id,
            request_id=request_id,
            actor_id=actor_id,
            not_found=DocumentNotFound,
        )
        return self._document(self._mapping(payload.get("document")))

    def unpublish_document(
        self, tenant_id: UUID, document_id: UUID, *, request_id: str, actor_id: UUID
    ) -> DocumentSummary:
        payload = self._request(
            "POST",
            f"/internal/documents/{document_id}/unpublish",
            tenant_id=tenant_id,
            request_id=request_id,
            actor_id=actor_id,
            not_found=DocumentNotFound,
        )
        return self._document(self._mapping(payload.get("document")))

    def _corpus_request(self, corpus: CorpusSelection) -> dict[str, Any]:
        if corpus.corpus_id is not None:
            return {"corpus_id": str(corpus.corpus_id)}
        return {
            "name": corpus.name,
            "visibility": corpus.visibility,
            "allowed_roles": list(corpus.allowed_roles),
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        tenant_id: UUID,
        request_id: str,
        actor_id: UUID,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        not_found: type[DocumentIngestionError] = CorpusNotFound,
    ) -> dict[str, Any]:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(tenant_id),
            user_id=str(actor_id),
            request_id=request_id,
            scope=self._scope,
        )
        headers = {"Authorization": f"Bearer {token}", "X-Request-ID": request_id}
        try:
            response = self._client.request(
                method,
                f"{self._base_url}{path}",
                headers=headers,
                params=params,
                json=json,
                timeout=60.0,
            )
        except httpx.HTTPError as exc:
            logger.warning("knowledge ingestion request failed: %s", exc)
            raise KnowledgeIngestionUnavailable("知识库服务暂不可用，请稍后重试") from exc
        self._raise_for_status(response, not_found)
        try:
            payload = response.json()
        except ValueError as exc:
            raise KnowledgeIngestionUnavailable("知识库服务返回了无效的响应") from exc
        if not isinstance(payload, dict):
            raise KnowledgeIngestionUnavailable("知识库服务返回了无效的响应")
        return payload

    def _raise_for_status(
        self, response: httpx.Response, not_found: type[DocumentIngestionError]
    ) -> None:
        if response.status_code < 400:
            return
        detail = self._detail(response)
        if response.status_code == 400:
            raise InvalidEnterpriseDocument(detail or "知识库拒绝了该上传请求")
        if response.status_code == 404:
            default = "未找到该文档" if not_found is DocumentNotFound else "未找到该语料库"
            raise not_found(detail or default)
        if response.status_code == 409:
            raise DocumentStateConflict(detail or "文档当前状态无法执行该操作")
        logger.warning(
            "knowledge ingestion returned %s: %s", response.status_code, detail or response.text
        )
        raise KnowledgeIngestionUnavailable("知识库服务暂不可用，请稍后重试")

    def _detail(self, response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return None
        if isinstance(payload, dict) and isinstance(payload.get("message"), str):
            return payload["message"]
        return None

    def _list(self, payload: dict[str, Any], key: str) -> list[Any]:
        items = payload.get(key)
        if not isinstance(items, list):
            raise KnowledgeIngestionUnavailable("知识库服务返回了无效的响应")
        return items

    def _mapping(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise KnowledgeIngestionUnavailable("知识库服务返回了无效的响应")
        return raw

    def _corpus(self, raw: Any) -> CorpusSummary:
        item = self._mapping(raw)
        try:
            return CorpusSummary(
                corpus_id=UUID(str(item["corpus_id"])),
                name=str(item["name"]),
                source_type=str(item["source_type"]),
                visibility=str(item["visibility"]),
                allowed_roles=tuple(str(role) for role in item.get("allowed_roles") or ()),
                document_count=int(item.get("document_count") or 0),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise KnowledgeIngestionUnavailable("知识库服务返回了无效的语料库") from exc

    def _document(self, raw: Any) -> DocumentSummary:
        item = self._mapping(raw)
        try:
            return DocumentSummary(
                document_id=UUID(str(item["document_id"])),
                corpus_id=UUID(str(item["corpus_id"])),
                title=str(item["title"]),
                filename=str(item["filename"]),
                status=str(item["status"]),
                error=str(item["error"]) if item.get("error") is not None else None,
                version=int(item.get("version") or 1),
                created_at=self._timestamp(item.get("created_at")),
                updated_at=self._timestamp(item.get("updated_at")),
                archive_path=self._text(item.get("archive_path")),
                archive_filename=self._text(item.get("archive_filename")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise KnowledgeIngestionUnavailable("知识库服务返回了无效的文档") from exc

    def _registered(self, raw: Any) -> RegisteredDocument:
        item = self._mapping(raw)
        try:
            return RegisteredDocument(
                document_id=UUID(str(item["document_id"])),
                title=str(item["title"]),
                filename=str(item["filename"]),
                status=str(item["status"]),
                reason=str(item["reason"]) if item.get("reason") is not None else None,
                version=int(item.get("version") or 1),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise KnowledgeIngestionUnavailable("知识库服务返回了无效的文档") from exc

    def _text(self, raw: Any) -> str | None:
        if raw is None:
            return None
        text = str(raw)
        return text or None

    def _timestamp(self, raw: Any) -> datetime | None:
        if raw is None:
            return None
        try:
            return datetime.fromisoformat(str(raw))
        except ValueError:
            return None


class KnowledgeIngestionGatewayCreator:
    """Creates the knowledge ingestion gateway used by the admin document portal."""

    def create(self) -> HttpKnowledgeIngestionGateway:
        return HttpKnowledgeIngestionGateway()


KnowledgeIngestionGatewayFactory = KnowledgeIngestionGatewayCreator()

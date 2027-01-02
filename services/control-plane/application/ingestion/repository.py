from __future__ import annotations

from typing import Protocol
from uuid import UUID

from application.identity.model import Tenant
from application.ingestion.model import (
    CorpusSelection,
    CorpusSummary,
    DocumentSummary,
    DocumentUpload,
    IngestionReceipt,
)


class TenantDirectory(Protocol):
    """Reads tenants from the control-plane identity store for ownership checks."""

    def find_tenant(self, tenant_id: UUID) -> Tenant | None: ...

    def list_active_tenants(self) -> list[Tenant]: ...


class KnowledgeIngestionGateway(Protocol):
    """Port towards the knowledge service internal HTTP ingestion API."""

    def list_corpora(
        self, tenant_id: UUID, *, request_id: str, actor_id: UUID
    ) -> list[CorpusSummary]: ...

    def list_documents(
        self, tenant_id: UUID, corpus_id: UUID, *, request_id: str, actor_id: UUID
    ) -> list[DocumentSummary]: ...

    def register_documents(
        self,
        tenant_id: UUID,
        corpus: CorpusSelection,
        documents: tuple[DocumentUpload, ...],
        *,
        request_id: str,
        actor_id: UUID,
    ) -> IngestionReceipt: ...

    def retry_document(
        self, tenant_id: UUID, document_id: UUID, *, request_id: str, actor_id: UUID
    ) -> DocumentSummary: ...

    def unpublish_document(
        self, tenant_id: UUID, document_id: UUID, *, request_id: str, actor_id: UUID
    ) -> DocumentSummary: ...

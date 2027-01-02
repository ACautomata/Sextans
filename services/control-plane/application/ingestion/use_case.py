from __future__ import annotations

from uuid import UUID

from application.identity.model import Tenant
from application.ingestion.model import (
    CorpusSelection,
    CorpusSummary,
    DocumentFormatPolicy,
    DocumentSummary,
    DocumentUpload,
    IngestionReceipt,
    InvalidEnterpriseDocument,
    TenantNotFound,
)
from application.ingestion.repository import (
    KnowledgeIngestionGateway,
    TenantDirectory,
)


class TenantOwnership:
    """Resolves the tenant an administrator acts on and rejects unknown or inactive ones."""

    def __init__(self, directory: TenantDirectory) -> None:
        self._directory = directory

    def require_active(self, tenant_id: UUID) -> Tenant:
        tenant = self._directory.find_tenant(tenant_id)
        if tenant is None or not tenant.is_active:
            raise TenantNotFound("租户不存在或已停用")
        return tenant


class ListActiveTenants:
    """Lists the active tenants an administrator can ingest documents into."""

    def __init__(self, directory: TenantDirectory) -> None:
        self._directory = directory

    def execute(self) -> list[Tenant]:
        return [tenant for tenant in self._directory.list_active_tenants() if tenant.is_active]


class ListEnterpriseCorpora:
    """Lists the corpora of an active tenant, including restricted ones."""

    def __init__(self, tenants: TenantOwnership, gateway: KnowledgeIngestionGateway) -> None:
        self._tenants = tenants
        self._gateway = gateway

    def execute(
        self, tenant_id: UUID, *, request_id: str, actor_id: UUID
    ) -> list[CorpusSummary]:
        tenant = self._tenants.require_active(tenant_id)
        return self._gateway.list_corpora(tenant.id, request_id=request_id, actor_id=actor_id)


class ListEnterpriseDocuments:
    """Lists the documents of one corpus with their status and failure reason."""

    def __init__(self, tenants: TenantOwnership, gateway: KnowledgeIngestionGateway) -> None:
        self._tenants = tenants
        self._gateway = gateway

    def execute(
        self, tenant_id: UUID, corpus_id: UUID, *, request_id: str, actor_id: UUID
    ) -> list[DocumentSummary]:
        tenant = self._tenants.require_active(tenant_id)
        return self._gateway.list_documents(
            tenant.id, corpus_id, request_id=request_id, actor_id=actor_id
        )


class IngestEnterpriseDocuments:
    """Validates the target corpus, format, size and ownership, then registers pending docs."""

    def __init__(
        self,
        tenants: TenantOwnership,
        gateway: KnowledgeIngestionGateway,
        policy: DocumentFormatPolicy | None = None,
    ) -> None:
        self._tenants = tenants
        self._gateway = gateway
        self._policy = policy if policy is not None else DocumentFormatPolicy()

    def execute(
        self,
        tenant_id: UUID,
        corpus: CorpusSelection,
        uploads: tuple[DocumentUpload, ...],
        *,
        request_id: str,
        actor_id: UUID,
    ) -> IngestionReceipt:
        if not uploads:
            raise InvalidEnterpriseDocument("至少需要上传一份文档")
        tenant = self._tenants.require_active(tenant_id)
        corpus.validate()
        for upload in uploads:
            self._policy.validate(upload)
        return self._gateway.register_documents(
            tenant.id, corpus.normalized(), uploads, request_id=request_id, actor_id=actor_id
        )


class RetryEnterpriseDocument:
    """Re-enqueues a failed document of an active tenant for indexing."""

    def __init__(self, tenants: TenantOwnership, gateway: KnowledgeIngestionGateway) -> None:
        self._tenants = tenants
        self._gateway = gateway

    def execute(
        self, tenant_id: UUID, document_id: UUID, *, request_id: str, actor_id: UUID
    ) -> DocumentSummary:
        tenant = self._tenants.require_active(tenant_id)
        return self._gateway.retry_document(
            tenant.id, document_id, request_id=request_id, actor_id=actor_id
        )


class UnpublishEnterpriseDocument:
    """Takes a document off the shelf so it no longer joins retrieval."""

    def __init__(self, tenants: TenantOwnership, gateway: KnowledgeIngestionGateway) -> None:
        self._tenants = tenants
        self._gateway = gateway

    def execute(
        self, tenant_id: UUID, document_id: UUID, *, request_id: str, actor_id: UUID
    ) -> DocumentSummary:
        tenant = self._tenants.require_active(tenant_id)
        return self._gateway.unpublish_document(
            tenant.id, document_id, request_id=request_id, actor_id=actor_id
        )

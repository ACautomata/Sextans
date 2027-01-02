from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from application.identity.model import Tenant
from application.ingestion.archive import ArchiveExpander
from application.ingestion.model import (
    ArchiveSkip,
    ArchiveSummary,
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
    """Validates the target corpus, format, size and ownership, then registers pending docs.

    An archive upload is expanded one level under the archive safety limits; each
    supported member becomes its own document, while unsupported, nested or empty
    members are reported back with a skip reason.
    """

    def __init__(
        self,
        tenants: TenantOwnership,
        gateway: KnowledgeIngestionGateway,
        policy: DocumentFormatPolicy | None = None,
        archive_expander: ArchiveExpander | None = None,
    ) -> None:
        self._tenants = tenants
        self._gateway = gateway
        self._policy = policy if policy is not None else DocumentFormatPolicy()
        self._archive_expander = archive_expander

    def execute(
        self,
        tenant_id: UUID,
        corpus: CorpusSelection,
        uploads: tuple[DocumentUpload, ...],
        *,
        request_id: str,
        actor_id: UUID,
        title_overrides: Mapping[str, str] | None = None,
    ) -> IngestionReceipt:
        if not uploads:
            raise InvalidEnterpriseDocument("至少需要上传一份文档")
        tenant = self._tenants.require_active(tenant_id)
        corpus.validate()
        accepted: list[DocumentUpload] = []
        skipped: list[ArchiveSkip] = []
        archive: ArchiveSummary | None = None
        for upload in uploads:
            if self._is_archive(upload.filename):
                expansion = self._archive_expander.expand(upload, title_overrides)
                accepted.extend(expansion.documents)
                skipped.extend(expansion.skipped)
                archive = ArchiveSummary(
                    filename=expansion.archive_filename, kind=expansion.kind
                )
            else:
                self._policy.validate(upload)
                accepted.append(upload)
        if not accepted:
            if skipped:
                raise InvalidEnterpriseDocument(
                    f"压缩包内没有可录入的受支持文档（{self._skip_summary(skipped)}）"
                )
            raise InvalidEnterpriseDocument("压缩包内没有可录入的受支持文档")
        receipt = self._gateway.register_documents(
            tenant.id,
            corpus.normalized(),
            tuple(accepted),
            request_id=request_id,
            actor_id=actor_id,
        )
        return IngestionReceipt(
            corpus=receipt.corpus,
            documents=receipt.documents,
            skipped=tuple(skipped),
            archive=archive,
        )

    def _is_archive(self, filename: str) -> bool:
        return self._archive_expander is not None and self._archive_expander.handles(filename)

    def _skip_summary(self, skipped: list[ArchiveSkip]) -> str:
        reasons = "；".join(f"{item.path}：{item.reason}" for item in skipped[:5])
        if len(skipped) > 5:
            reasons += f"；等共 {len(skipped)} 项"
        return reasons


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

from __future__ import annotations

import json
from uuid import UUID

from application.audit.model import AuditAction
from application.ingestion.archive import ArchiveExpander, ArchiveLimits
from application.ingestion.model import (
    CorpusSelection,
    DocumentFormatPolicy,
    DocumentSummary,
    DocumentUpload,
    IngestionReceipt,
    InvalidEnterpriseDocument,
)
from application.ingestion.use_case import (
    IngestEnterpriseDocuments,
    ListActiveTenants,
    ListEnterpriseCorpora,
    ListEnterpriseDocuments,
    RetryEnterpriseDocument,
    TenantOwnership,
    UnpublishEnterpriseDocument,
)
from django.conf import settings
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.common import Uuid7
from sextans.contracts import ErrorCode

from adapter.archive.archive_reader import StandardArchiveReader
from adapter.db.tenant_directory import DjangoTenantDirectory
from adapter.knowledge.ingestion_client import (
    HttpKnowledgeIngestionGateway,
    KnowledgeIngestionGatewayFactory,
)
from adapter.web.audit import RequestAudit
from adapter.web.auth import CsrfEnforcer
from adapter.web.errors import ApiErrorResponse
from adapter.web.schemas import (
    AdminCorporaEnvelopeSerializer,
    AdminDocumentActionRequestSerializer,
    AdminDocumentEnvelopeSerializer,
    AdminDocumentsEnvelopeSerializer,
    AdminIngestionEnvelopeSerializer,
    AdminIngestionRequestSerializer,
    AdminTenantsEnvelopeSerializer,
    ErrorResponseSerializer,
)
from adapter.web.serializers import ApiSerializer

TENANT_ID_PARAMETER = OpenApiParameter(
    "tenant_id",
    OpenApiParameter.QUERY,
    required=True,
    description="归属租户编号（管理端只允许操作处于启用状态的租户）。",
)
CORPUS_ID_PARAMETER = OpenApiParameter(
    "corpus_id",
    OpenApiParameter.QUERY,
    required=True,
    description="语料库编号。",
)


class AdminDocumentServices:
    """Assembles the tenant check and knowledge gateway the admin document views act through."""

    def __init__(self) -> None:
        self._tenants = TenantOwnership(DjangoTenantDirectory())
        self._gateway_creator = KnowledgeIngestionGatewayFactory

    @property
    def tenants(self) -> TenantOwnership:
        return self._tenants

    def gateway(self) -> HttpKnowledgeIngestionGateway:
        return self._gateway_creator.create()


class AdminRequestReader:
    """Parses admin-portal request parameters and uploads into ingestion inputs."""

    def request_id(self, request) -> str:
        return getattr(request, "request_id", None) or str(Uuid7.new())

    def query_uuid(self, request, name: str) -> UUID:
        return self._uuid(request.query_params.get(name), name)

    def data_uuid(self, data, name: str) -> UUID:
        return self._uuid(data.get(name), name)

    def optional_data_uuid(self, data, name: str) -> UUID | None:
        raw = data.get(name)
        if raw in (None, ""):
            return None
        return self._uuid(raw, name)

    def optional_text(self, data, name: str) -> str | None:
        raw = data.get(name)
        if raw is None:
            return None
        text = str(raw).strip()
        return text or None

    def roles(self, data) -> tuple[str, ...]:
        if hasattr(data, "getlist"):
            raw = data.getlist("allowed_roles")
        else:
            raw = data.get("allowed_roles") or []
        if isinstance(raw, str):
            raw = [raw]
        return tuple(str(item).strip() for item in raw if str(item).strip())

    def title_overrides(self, data) -> dict[str, str]:
        raw = data.get("title_overrides")
        if raw in (None, ""):
            return {}
        if isinstance(raw, dict):
            mapping = raw
        else:
            try:
                mapping = json.loads(str(raw))
            except ValueError as exc:
                raise InvalidEnterpriseDocument(
                    "标题覆盖格式无效，应为 JSON 对象（包内相对路径到标题）"
                ) from exc
        if not isinstance(mapping, dict):
            raise InvalidEnterpriseDocument(
                "标题覆盖格式无效，应为 JSON 对象（包内相对路径到标题）"
            )
        overrides: dict[str, str] = {}
        for key, value in mapping.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise InvalidEnterpriseDocument("标题覆盖的路径与标题都必须是字符串")
            overrides[key] = value
        return overrides

    def _uuid(self, raw: object, name: str) -> UUID:
        if raw in (None, ""):
            raise InvalidEnterpriseDocument(f"缺少 {name}")
        try:
            return UUID(str(raw))
        except ValueError as exc:
            raise InvalidEnterpriseDocument(f"{name} 无效") from exc


class AdminTenantListView(APIView):
    """Lists active tenants an administrator can ingest enterprise documents into."""

    admin_view = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(responses=AdminTenantsEnvelopeSerializer)
    def get(self, request):
        tenants = ListActiveTenants(DjangoTenantDirectory()).execute()
        return Response({"tenants": [ApiSerializer.admin_tenant(t) for t in tenants]})


class AdminCorporaView(APIView):
    """Lists the corpora of a tenant for the admin portal corpus picker."""

    admin_view = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        parameters=[TENANT_ID_PARAMETER],
        responses={
            200: AdminCorporaEnvelopeSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    )
    def get(self, request):
        reader = AdminRequestReader()
        services = AdminDocumentServices()
        tenant_id = reader.query_uuid(request, "tenant_id")
        corpora = ListEnterpriseCorpora(services.tenants, services.gateway()).execute(
            tenant_id, request_id=reader.request_id(request), actor_id=request.admin_account.id
        )
        return Response({"corpora": [ApiSerializer.corpus_summary(item) for item in corpora]})


class AdminDocumentsView(APIView):
    """Lists documents of a corpus and accepts a single enterprise-document upload."""

    admin_view = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        parameters=[TENANT_ID_PARAMETER, CORPUS_ID_PARAMETER],
        responses={
            200: AdminDocumentsEnvelopeSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    )
    def get(self, request):
        reader = AdminRequestReader()
        services = AdminDocumentServices()
        tenant_id = reader.query_uuid(request, "tenant_id")
        corpus_id = reader.query_uuid(request, "corpus_id")
        documents = ListEnterpriseDocuments(services.tenants, services.gateway()).execute(
            tenant_id,
            corpus_id,
            request_id=reader.request_id(request),
            actor_id=request.admin_account.id,
        )
        return Response(
            {"documents": [ApiSerializer.document_summary(item) for item in documents]}
        )

    @extend_schema(
        request=AdminIngestionRequestSerializer,
        responses={
            200: AdminIngestionEnvelopeSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    )
    def post(self, request):
        CsrfEnforcer.enforce(request)
        reader = AdminRequestReader()
        services = AdminDocumentServices()
        data = request.data
        tenant_id = reader.data_uuid(data, "tenant_id")
        corpus = CorpusSelection(
            corpus_id=reader.optional_data_uuid(data, "corpus_id"),
            name=reader.optional_text(data, "corpus_name"),
            visibility=reader.optional_text(data, "visibility") or "tenant",
            allowed_roles=reader.roles(data),
        )
        title = reader.optional_text(data, "title")
        title_overrides = reader.title_overrides(data)
        upload_file = request.FILES.get("file")
        if upload_file is None:
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, "请选择要上传的文档", 400, request
            )
        filename = str(upload_file.name or "")
        upload = DocumentUpload(filename=filename, content=upload_file.read(), title=title)
        policy = DocumentFormatPolicy(max_bytes=settings.ADMIN_DOCUMENT_MAX_BYTES)
        receipt = IngestEnterpriseDocuments(
            services.tenants,
            services.gateway(),
            policy,
            self._archive_expander(),
        ).execute(
            tenant_id,
            corpus,
            (upload,),
            request_id=reader.request_id(request),
            actor_id=request.admin_account.id,
            title_overrides=title_overrides,
        )
        AdminDocumentAudit(request).record_ingestion(
            tenant_id=tenant_id, actor_id=request.admin_account.id, receipt=receipt
        )
        return Response(
            {
                "corpus": ApiSerializer.corpus_summary(receipt.corpus),
                "documents": [
                    ApiSerializer.registered_document(item) for item in receipt.documents
                ],
                "skipped": [ApiSerializer.archive_skip(item) for item in receipt.skipped],
                "archive": (
                    ApiSerializer.archive_summary(receipt.archive)
                    if receipt.archive is not None
                    else None
                ),
            }
        )

    def _archive_expander(self) -> ArchiveExpander:
        limits = ArchiveLimits(
            max_archive_bytes=settings.ADMIN_ARCHIVE_MAX_BYTES,
            max_extracted_bytes=settings.ADMIN_ARCHIVE_MAX_EXTRACTED_BYTES,
            max_file_count=settings.ADMIN_ARCHIVE_MAX_FILES,
            max_file_bytes=settings.ADMIN_ARCHIVE_MAX_FILE_BYTES,
            max_compression_ratio=settings.ADMIN_ARCHIVE_MAX_COMPRESSION_RATIO,
        )
        return ArchiveExpander(StandardArchiveReader(), limits)


class AdminDocumentAudit:
    """Records document-management audit entries for the admin portal."""

    def __init__(self, request) -> None:
        self._audit = RequestAudit.of(request)

    def record_ingestion(
        self, *, tenant_id: UUID, actor_id: UUID, receipt: IngestionReceipt
    ) -> None:
        self._record(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=AuditAction.DOCUMENT_INGESTED,
            resource_type="corpus",
            resource_id=receipt.corpus.corpus_id,
            detail={
                "corpus_id": str(receipt.corpus.corpus_id),
                "corpus_name": receipt.corpus.name,
                "documents": [
                    {
                        "document_id": str(item.document_id),
                        "filename": item.filename,
                        "status": item.status,
                    }
                    for item in receipt.documents
                ],
                "archive": (
                    {"filename": receipt.archive.filename, "kind": receipt.archive.kind}
                    if receipt.archive is not None
                    else None
                ),
                "skipped": [
                    {"path": item.path, "reason": item.reason} for item in receipt.skipped
                ],
            },
        )

    def record_document(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        action: AuditAction,
        document: DocumentSummary,
    ) -> None:
        self._record(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action,
            resource_type="document",
            resource_id=document.document_id,
            detail={
                "corpus_id": str(document.corpus_id),
                "document_id": str(document.document_id),
                "filename": document.filename,
                "status": document.status,
            },
        )

    def _record(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        action: AuditAction,
        resource_type: str,
        resource_id: UUID,
        detail: dict,
    ) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail,
        )


class AdminDocumentRetryView(APIView):
    """Re-enqueues a failed enterprise document for indexing."""

    admin_view = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        request=AdminDocumentActionRequestSerializer,
        responses={
            200: AdminDocumentEnvelopeSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    )
    def post(self, request, document_id: UUID):
        CsrfEnforcer.enforce(request)
        reader = AdminRequestReader()
        services = AdminDocumentServices()
        tenant_id = reader.data_uuid(request.data, "tenant_id")
        actor_id = request.admin_account.id
        document = RetryEnterpriseDocument(services.tenants, services.gateway()).execute(
            tenant_id,
            document_id,
            request_id=reader.request_id(request),
            actor_id=actor_id,
        )
        AdminDocumentAudit(request).record_document(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=AuditAction.DOCUMENT_RETRIED,
            document=document,
        )
        return Response({"document": ApiSerializer.document_summary(document)})


class AdminDocumentUnpublishView(APIView):
    """Takes an enterprise document off the shelf so it no longer joins retrieval."""

    admin_view = True
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        request=AdminDocumentActionRequestSerializer,
        responses={
            200: AdminDocumentEnvelopeSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    )
    def post(self, request, document_id: UUID):
        CsrfEnforcer.enforce(request)
        reader = AdminRequestReader()
        services = AdminDocumentServices()
        tenant_id = reader.data_uuid(request.data, "tenant_id")
        actor_id = request.admin_account.id
        document = UnpublishEnterpriseDocument(services.tenants, services.gateway()).execute(
            tenant_id,
            document_id,
            request_id=reader.request_id(request),
            actor_id=actor_id,
        )
        AdminDocumentAudit(request).record_document(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=AuditAction.DOCUMENT_UNPUBLISHED,
            document=document,
        )
        return Response({"document": ApiSerializer.document_summary(document)})

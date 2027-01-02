from __future__ import annotations

import base64
import io
import json
import os
import stat
import tarfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from adapter.db.identity.models import AdminAccount as AdminAccountRow
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.knowledge.ingestion_client import (
    HttpKnowledgeIngestionGateway,
    KnowledgeIngestionGatewayFactory,
)
from application.ingestion.archive import ArchiveLimits
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from sextans.common import InternalToken

ADMIN_PASSWORD = "Sextans-Admin-Portrait-2026"
MARKDOWN = "# 中试报告\n\n## 1 结论\n\n磷酸锰铁锂正极材料。\n".encode()


class FakeKnowledgeService:
    """In-memory stand-in for the knowledge service internal HTTP API."""

    def __init__(self, secret: str, scope: str = "knowledge:ingest") -> None:
        self.secret = secret
        self.scope = scope
        self.requests: list[dict] = []
        self.corpora: dict[str, dict] = {}
        self.documents: dict[str, list[dict]] = {}
        self.claims: dict | None = None
        self.failure: Exception | None = None
        self.error_response: httpx.Response | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": dict(request.url.params),
                "headers": dict(request.headers),
                "json": self._json_body(request),
            }
        )
        if self.failure is not None:
            raise self.failure
        if self.error_response is not None:
            return self.error_response
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.claims = InternalToken.verify(
            token, secret=self.secret, required_scope=self.scope
        )
        tenant_id = self.claims["tenant_id"]
        if request.method == "GET" and request.url.path == "/internal/corpora":
            return httpx.Response(
                200,
                json={
                    "corpora": [
                        corpus
                        for corpus in self.corpora.values()
                        if corpus["tenant_id"] == tenant_id
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/internal/documents":
            corpus_id = request.url.params.get("corpus_id", "")
            return httpx.Response(200, json={"documents": self.documents.get(corpus_id, [])})
        if request.method == "POST" and request.url.path == "/internal/documents":
            payload = self._json_body(request)
            corpus = self.resolve_corpus(tenant_id, payload["corpus"])
            created = [self.register_document(item) for item in payload["documents"]]
            return httpx.Response(200, json={"corpus": corpus, "documents": created})
        parts = request.url.path.strip("/").split("/")
        if request.method == "POST" and len(parts) == 4 and parts[:2] == [
            "internal",
            "documents",
        ]:
            return self.change_document(parts[2], parts[3])
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": "not found"})

    def change_document(self, document_id: str, action: str) -> httpx.Response:
        document = self.find_document(document_id)
        if document is None:
            return httpx.Response(
                404, json={"code": "NOT_FOUND", "message": "未找到该文档"}
            )
        if action == "retry":
            if document["status"] != "failed":
                return httpx.Response(
                    409,
                    json={"code": "CONFLICT", "message": "只有失败的文档可以重试"},
                )
            document["status"] = "pending"
            document["error"] = None
        elif action == "unpublish":
            document["status"] = "archived"
            document["error"] = None
        else:
            return httpx.Response(404, json={"code": "NOT_FOUND", "message": "not found"})
        return httpx.Response(200, json={"document": document})

    def find_document(self, document_id: str) -> dict | None:
        for documents in self.documents.values():
            for document in documents:
                if document["document_id"] == document_id:
                    return document
        return None

    def resolve_corpus(self, tenant_id: str, requested: dict) -> dict:
        corpus_id = requested.get("corpus_id")
        if corpus_id:
            return self.corpora[corpus_id]
        corpus_id = str(uuid4())
        corpus = {
            "tenant_id": tenant_id,
            "corpus_id": corpus_id,
            "name": requested["name"],
            "source_type": "internal_report",
            "visibility": requested.get("visibility", "tenant"),
            "allowed_roles": list(requested.get("allowed_roles") or []),
            "document_count": 0,
        }
        self.corpora[corpus_id] = corpus
        return {key: value for key, value in corpus.items() if key != "tenant_id"}

    def register_document(self, item: dict) -> dict:
        document_id = str(uuid4())
        title = item.get("title") or Path(item["filename"]).stem
        entry = {
            "document_id": document_id,
            "title": title,
            "filename": item["filename"],
            "status": "pending",
            "reason": None,
            "version": 1,
        }
        return entry

    def seed_corpus(
        self, *, name: str = "内部报告库", source_type: str = "internal_report"
    ) -> dict:
        corpus_id = str(uuid4())
        return {
            "tenant_id": None,
            "corpus_id": corpus_id,
            "name": name,
            "source_type": source_type,
            "visibility": "tenant",
            "allowed_roles": [],
            "document_count": 0,
        }

    @staticmethod
    def _json_body(request: httpx.Request) -> dict | None:
        if not request.content:
            return None
        if request.headers.get("content-type", "").startswith("application/json"):
            return json.loads(request.content)
        return None


class TestAdminDocumentsApi:
    @pytest.fixture(autouse=True)
    def knowledge(self, monkeypatch):
        fake = FakeKnowledgeService(secret=settings.INTERNAL_JWT_SECRET)
        client = httpx.Client(transport=httpx.MockTransport(fake.handler))
        monkeypatch.setattr(
            KnowledgeIngestionGatewayFactory,
            "create",
            lambda: HttpKnowledgeIngestionGateway(client=client),
        )
        yield fake
        client.close()

    def create_tenant(self, *, status: str = "active", name: str = "演示租户") -> TenantRow:
        return TenantRow.objects.using("default").create(
            name=name, slug=f"demo-{uuid4().hex[:8]}", status=status
        )

    def create_admin(self, username: str = "admin") -> AdminAccountRow:
        return AdminAccountRow.objects.using("default").create(
            username=username, password_hash=make_password(ADMIN_PASSWORD)
        )

    def login_admin(self, username: str = "admin") -> Client:
        client = Client()
        response = client.post(
            "/api/admin/login",
            data=json.dumps({"username": username, "password": ADMIN_PASSWORD}),
            content_type="application/json",
        )
        assert response.status_code == 200
        return client

    def upload(
        self,
        client: Client,
        *,
        tenant_id: UUID,
        filename: str = "report.md",
        content: bytes = MARKDOWN,
        **fields,
    ):
        data = {"tenant_id": str(tenant_id), **{k: v for k, v in fields.items() if v is not None}}
        data["file"] = SimpleUploadedFile(filename, content, content_type="text/markdown")
        return client.post("/api/admin/documents", data=data)

    def seed_corpus_for(self, fake: FakeKnowledgeService, tenant: TenantRow, **kwargs) -> dict:
        corpus = fake.seed_corpus(**kwargs)
        corpus["tenant_id"] = str(tenant.id)
        fake.corpora[corpus["corpus_id"]] = corpus
        return corpus

    def seed_document(
        self, fake: FakeKnowledgeService, corpus: dict, *, status: str, error: str | None
    ) -> dict:
        document = {
            "document_id": str(uuid4()),
            "corpus_id": corpus["corpus_id"],
            "title": "中试报告",
            "filename": "report.pdf",
            "archive_path": None,
            "archive_filename": None,
            "status": status,
            "error": error,
            "version": 1,
            "created_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
        }
        fake.documents.setdefault(corpus["corpus_id"], []).append(document)
        return document

    def document_action(self, client: Client, document_id: str, action: str, *, tenant_id):
        return client.post(
            f"/api/admin/documents/{document_id}/{action}",
            data=json.dumps({"tenant_id": str(tenant_id)}),
            content_type="application/json",
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_lists_tenants_corpora_and_documents_with_status_and_failure_reason(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        active = self.create_tenant(name="示例电池材料有限公司")
        self.create_tenant(name="已停用租户", status="suspended")
        admin = self.create_admin()
        corpus = self.seed_corpus_for(knowledge, active)
        knowledge.documents[corpus["corpus_id"]] = [
            {
                "document_id": str(uuid4()),
                "corpus_id": corpus["corpus_id"],
                "title": "中试报告",
                "filename": "report.pdf",
                "status": "failed",
                "error": "不支持的文档格式：pdf",
                "version": 1,
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
        ]
        client = self.login_admin()
        assert Client().get("/api/admin/tenants").status_code == 401
        assert Client().get("/api/admin/corpora").status_code == 401
        assert Client().get("/api/admin/documents").status_code == 401

        tenants = client.get("/api/admin/tenants")
        assert tenants.status_code == 200
        assert tenants.json() == {
            "tenants": [{"id": str(active.id), "name": active.name, "slug": active.slug}]
        }

        corpora = client.get(f"/api/admin/corpora?tenant_id={active.id}")
        assert corpora.status_code == 200
        assert corpora.json()["corpora"] == [
            {
                "corpus_id": corpus["corpus_id"],
                "name": corpus["name"],
                "source_type": "internal_report",
                "visibility": "tenant",
                "allowed_roles": [],
                "document_count": 0,
            }
        ]
        assert knowledge.claims is not None
        assert knowledge.claims["tenant_id"] == str(active.id)
        assert knowledge.claims["user_id"] == str(admin.id)
        assert knowledge.claims["scope"] == "knowledge:ingest"

        documents = client.get(
            f"/api/admin/documents?tenant_id={active.id}&corpus_id={corpus['corpus_id']}"
        )
        assert documents.status_code == 200
        listing = documents.json()["documents"]
        assert listing[0]["filename"] == "report.pdf"
        assert listing[0]["status"] == "failed"
        assert listing[0]["error"] == "不支持的文档格式：pdf"
        assert listing[0]["archive_path"] is None
        assert listing[0]["archive_filename"] is None
        assert knowledge.requests[-1]["path"] == "/internal/documents"
        assert knowledge.requests[-1]["query"] == {"corpus_id": corpus["corpus_id"]}

    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_document_list_exposes_archive_source_path(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        self.create_admin()
        corpus = self.seed_corpus_for(knowledge, tenant)
        knowledge.documents[corpus["corpus_id"]] = [
            {
                "document_id": str(uuid4()),
                "corpus_id": corpus["corpus_id"],
                "title": "report.md",
                "filename": "report.md",
                "archive_path": "docs/report.md",
                "archive_filename": "bundle.zip",
                "status": "indexed",
                "error": None,
                "version": 1,
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
        ]
        client = self.login_admin()

        listed = client.get(
            f"/api/admin/documents?tenant_id={tenant.id}&corpus_id={corpus['corpus_id']}"
        )
        assert listed.status_code == 200
        document = listed.json()["documents"][0]
        assert document["archive_path"] == "docs/report.md"
        assert document["archive_filename"] == "bundle.zip"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_uploads_single_document_into_existing_corpus(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        admin = self.create_admin()
        corpus = self.seed_corpus_for(knowledge, tenant)
        client = self.login_admin()

        response = self.upload(
            client,
            tenant_id=tenant.id,
            corpus_id=corpus["corpus_id"],
            title="中试报告",
            filename="report.md",
            content=MARKDOWN,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["corpus"]["corpus_id"] == corpus["corpus_id"]
        assert body["documents"][0]["title"] == "中试报告"
        assert body["documents"][0]["filename"] == "report.md"
        assert body["documents"][0]["status"] == "pending"

        sent = knowledge.requests[-1]
        assert sent["method"] == "POST"
        assert sent["path"] == "/internal/documents"
        assert knowledge.claims is not None
        assert knowledge.claims["tenant_id"] == str(tenant.id)
        assert knowledge.claims["user_id"] == str(admin.id)
        assert sent["json"]["corpus"] == {"corpus_id": corpus["corpus_id"]}
        assert sent["json"]["documents"] == [
            {
                "filename": "report.md",
                "title": "中试报告",
                "content_base64": base64.b64encode(MARKDOWN).decode("ascii"),
                "metadata": {},
            }
        ]
        audit = AuditLogRow.objects.using("session").filter(action="admin.document_ingested")
        assert audit.count() == 1
        assert audit.first().actor_id == admin.id
        assert audit.first().tenant_id == tenant.id

    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_creates_new_internal_report_corpus_with_visibility_and_allowed_roles(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        self.create_admin()
        client = self.login_admin()

        response = self.upload(
            client,
            tenant_id=tenant.id,
            corpus_name="企业研发报告",
            visibility="restricted",
            allowed_roles=["member"],
            filename="report.docx",
            content=b"%PDF-1.4 fake docx bytes",
        )
        assert response.status_code == 200
        body = response.json()
        assert body["corpus"]["name"] == "企业研发报告"
        assert body["corpus"]["source_type"] == "internal_report"
        assert body["corpus"]["visibility"] == "restricted"
        assert body["corpus"]["allowed_roles"] == ["member"]
        assert knowledge.requests[-1]["json"]["corpus"] == {
            "name": "企业研发报告",
            "visibility": "restricted",
            "allowed_roles": ["member"],
        }

    @pytest.mark.django_db(databases=["default", "session"])
    def test_unsupported_format_is_rejected_with_reason_without_calling_knowledge(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        self.create_admin()
        client = self.login_admin()

        response = self.upload(
            client,
            tenant_id=tenant.id,
            corpus_name="企业研发报告",
            filename="notes.txt",
            content=b"plain text",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"
        assert "不支持的文件格式：.txt" in response.json()["message"]
        assert "PDF" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(ADMIN_DOCUMENT_MAX_BYTES=8)
    def test_oversized_document_is_rejected_with_reason(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        self.create_admin()
        client = self.login_admin()

        response = self.upload(
            client, tenant_id=tenant.id, corpus_name="新库", content=b"0123456789"
        )
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"
        assert "文件大小超过上限" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_upload_validates_corpus_selection_roles_and_tenant_ownership(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        suspended = self.create_tenant(name="停用租户", status="suspended")
        self.create_admin()
        client = self.login_admin()

        neither = self.upload(client, tenant_id=tenant.id)
        assert neither.status_code == 400
        assert neither.json()["code"] == "INVALID_INPUT"

        both = self.upload(
            client,
            tenant_id=tenant.id,
            corpus_id=str(uuid4()),
            corpus_name="新库",
        )
        assert both.status_code == 400

        restricted_without_roles = self.upload(
            client,
            tenant_id=tenant.id,
            corpus_name="新库",
            visibility="restricted",
        )
        assert restricted_without_roles.status_code == 400
        assert "允许角色" in restricted_without_roles.json()["message"]

        invalid_role = self.upload(
            client,
            tenant_id=tenant.id,
            corpus_name="新库",
            visibility="restricted",
            allowed_roles=["auditor"],
        )
        assert invalid_role.status_code == 400

        unknown_tenant = self.upload(client, tenant_id=uuid4(), corpus_name="新库")
        assert unknown_tenant.status_code == 404
        assert unknown_tenant.json()["code"] == "NOT_FOUND"

        suspended_tenant = self.upload(client, tenant_id=suspended.id, corpus_name="新库")
        assert suspended_tenant.status_code == 404
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_knowledge_failures_surface_as_upstream_unavailable(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        self.create_admin()
        client = self.login_admin()

        knowledge.failure = httpx.ConnectError("connection refused")
        unreachable = self.upload(client, tenant_id=tenant.id, corpus_name="新库")
        assert unreachable.status_code == 503
        assert unreachable.json()["code"] == "UPSTREAM_UNAVAILABLE"

        knowledge.failure = None
        knowledge.error_response = httpx.Response(
            500, json={"code": "UPSTREAM_UNAVAILABLE", "message": "knowledge down"}
        )
        broken = self.upload(client, tenant_id=tenant.id, corpus_name="新库")
        assert broken.status_code == 503

    @pytest.mark.django_db(databases=["default", "session"])
    def test_knowledge_validation_rejection_is_surfaced_with_reason(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        self.create_admin()
        client = self.login_admin()
        knowledge.error_response = httpx.Response(
            400, json={"code": "INVALID_INPUT", "message": "不支持的文档格式：txt"}
        )

        response = self.upload(client, tenant_id=tenant.id, corpus_name="新库")
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"
        assert response.json()["message"] == "不支持的文档格式：txt"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_workbench_session_cannot_upload_documents(self) -> None:
        tenant = self.create_tenant()
        UserRow.objects.using("default").create(
            tenant=tenant,
            username="demo",
            role="member",
            password_hash=make_password("demo-password-2026"),
        )
        member = Client()
        login = member.post(
            "/api/auth/login",
            data=json.dumps({"username": "demo", "password": "demo-password-2026"}),
            content_type="application/json",
        )
        assert login.status_code == 200
        response = self.upload(member, tenant_id=tenant.id, corpus_name="新库")
        assert response.status_code == 401
    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_retries_failed_document_and_records_audit(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        admin = self.create_admin()
        corpus = self.seed_corpus_for(knowledge, tenant)
        failed = self.seed_document(
            knowledge, corpus, status="failed", error="文档没有可解析的文本内容"
        )
        client = self.login_admin()

        response = self.document_action(client, failed["document_id"], "retry", tenant_id=tenant.id)
        assert response.status_code == 200
        document = response.json()["document"]
        assert document["document_id"] == failed["document_id"]
        assert document["status"] == "pending"
        assert document["error"] is None

        sent = knowledge.requests[-1]
        assert sent["method"] == "POST"
        assert sent["path"] == f"/internal/documents/{failed['document_id']}/retry"
        assert knowledge.claims is not None
        assert knowledge.claims["tenant_id"] == str(tenant.id)
        assert knowledge.claims["user_id"] == str(admin.id)
        assert knowledge.claims["scope"] == "knowledge:ingest"

        audit = AuditLogRow.objects.using("session").filter(action="admin.document_retried")
        assert audit.count() == 1
        entry = audit.first()
        assert entry.actor_id == admin.id
        assert entry.tenant_id == tenant.id
        assert entry.resource_type == "document"
        assert str(entry.resource_id) == failed["document_id"]
        assert entry.detail["corpus_id"] == corpus["corpus_id"]
        assert entry.detail["filename"] == "report.pdf"
        assert entry.detail["status"] == "pending"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_admin_unpublishes_document_and_records_audit(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        admin = self.create_admin()
        corpus = self.seed_corpus_for(knowledge, tenant)
        indexed = self.seed_document(knowledge, corpus, status="indexed", error=None)
        client = self.login_admin()

        response = self.document_action(
            client, indexed["document_id"], "unpublish", tenant_id=tenant.id
        )
        assert response.status_code == 200
        document = response.json()["document"]
        assert document["document_id"] == indexed["document_id"]
        assert document["status"] == "archived"

        sent = knowledge.requests[-1]
        assert sent["method"] == "POST"
        assert sent["path"] == f"/internal/documents/{indexed['document_id']}/unpublish"
        assert knowledge.claims is not None
        assert knowledge.claims["tenant_id"] == str(tenant.id)
        assert knowledge.claims["user_id"] == str(admin.id)
        assert knowledge.claims["scope"] == "knowledge:ingest"

        audit = AuditLogRow.objects.using("session").filter(action="admin.document_unpublished")
        assert audit.count() == 1
        entry = audit.first()
        assert entry.actor_id == admin.id
        assert entry.tenant_id == tenant.id
        assert entry.resource_type == "document"
        assert str(entry.resource_id) == indexed["document_id"]
        assert entry.detail["corpus_id"] == corpus["corpus_id"]
        assert entry.detail["filename"] == "report.pdf"
        assert entry.detail["status"] == "archived"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_document_management_requires_admin_session_and_active_tenant(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        suspended = self.create_tenant(name="停用租户", status="suspended")
        self.create_admin()
        corpus = self.seed_corpus_for(knowledge, tenant)
        failed = self.seed_document(knowledge, corpus, status="failed", error="解析失败")

        anonymous = Client()
        assert (
            self.document_action(
                anonymous, failed["document_id"], "retry", tenant_id=tenant.id
            ).status_code
            == 401
        )
        assert (
            self.document_action(
                anonymous, failed["document_id"], "unpublish", tenant_id=tenant.id
            ).status_code
            == 401
        )
        assert knowledge.requests == []

        client = self.login_admin()
        unknown_tenant = self.document_action(
            client, failed["document_id"], "retry", tenant_id=uuid4()
        )
        assert unknown_tenant.status_code == 404
        assert unknown_tenant.json()["code"] == "NOT_FOUND"
        suspended_tenant = self.document_action(
            client, failed["document_id"], "unpublish", tenant_id=suspended.id
        )
        assert suspended_tenant.status_code == 404
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_document_management_surfaces_knowledge_conflicts_and_missing_documents(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        self.create_admin()
        corpus = self.seed_corpus_for(knowledge, tenant)
        indexed = self.seed_document(knowledge, corpus, status="indexed", error=None)
        client = self.login_admin()

        conflict = self.document_action(
            client, indexed["document_id"], "retry", tenant_id=tenant.id
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "CONFLICT"
        assert conflict.json()["message"] == "只有失败的文档可以重试"

        missing = self.document_action(
            client, str(uuid4()), "unpublish", tenant_id=tenant.id
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "NOT_FOUND"
        assert missing.json()["message"] == "未找到该文档"


class TestAdminArchiveIngestion:
    """Archive batch ingestion: one-level extraction, safety rules and per-item results."""

    @pytest.fixture(autouse=True)
    def knowledge(self, monkeypatch):
        fake = FakeKnowledgeService(secret=settings.INTERNAL_JWT_SECRET)
        client = httpx.Client(transport=httpx.MockTransport(fake.handler))
        monkeypatch.setattr(
            KnowledgeIngestionGatewayFactory,
            "create",
            lambda: HttpKnowledgeIngestionGateway(client=client),
        )
        yield fake
        client.close()

    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}", status="active"
        )

    def login_admin(self) -> Client:
        AdminAccountRow.objects.using("default").create(
            username="admin", password_hash=make_password(ADMIN_PASSWORD)
        )
        client = Client()
        response = client.post(
            "/api/admin/login",
            data=json.dumps({"username": "admin", "password": ADMIN_PASSWORD}),
            content_type="application/json",
        )
        assert response.status_code == 200
        return client

    def zip_bytes(self, entries: dict[str, bytes] | list[tuple[zipfile.ZipInfo, bytes]]) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            if isinstance(entries, dict):
                for name, content in entries.items():
                    archive.writestr(name, content)
            else:
                for info, content in entries:
                    archive.writestr(info, content)
        return buffer.getvalue()

    def tar_gz_bytes(self, entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for info, content in entries:
                if content is None:
                    archive.addfile(info)
                else:
                    archive.addfile(info, io.BytesIO(content))
        return buffer.getvalue()

    def tar_file(
        self, name: str, content: bytes = b"", **overrides
    ) -> tuple[tarfile.TarInfo, bytes]:
        info = tarfile.TarInfo(name)
        info.size = len(content)
        for key, value in overrides.items():
            setattr(info, key, value)
        return info, content

    def upload_archive(
        self,
        client: Client,
        *,
        tenant_id: UUID,
        filename: str,
        content: bytes,
        **fields,
    ):
        data = {"tenant_id": str(tenant_id), **{k: v for k, v in fields.items() if v is not None}}
        data["file"] = SimpleUploadedFile(
            filename, content, content_type="application/octet-stream"
        )
        return client.post("/api/admin/documents", data=data)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_uploads_zip_archive_expands_supported_members_and_reports_skips(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes(
            {
                "docs/report.md": "# 中试报告\n\n磷酸锰铁锂正极材料。\n".encode(),
                "slides/overview.html": (
                    "<html><body><h1>概览</h1><p>正文</p></body></html>"
                ).encode(),
                "docs/notes.txt": b"plain text",
                "docs/nested.zip": self.zip_bytes({"inner.md": "# 内部文档\n\n正文".encode()}),
                "docs/empty.md": b"",
            }
        )

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 200
        body = response.json()
        assert body["archive"] == {"filename": "bundle.zip", "kind": "zip"}
        assert [item["filename"] for item in body["documents"]] == [
            "report.md",
            "overview.html",
        ]
        assert [item["title"] for item in body["documents"]] == ["report.md", "overview.html"]
        assert [item["status"] for item in body["documents"]] == ["pending", "pending"]
        skipped = {item["path"]: item for item in body["skipped"]}
        assert set(skipped) == {"docs/notes.txt", "docs/nested.zip", "docs/empty.md"}
        assert "不支持的文件格式：.txt" in skipped["docs/notes.txt"]["reason"]
        assert skipped["docs/notes.txt"]["filename"] == "notes.txt"
        assert "嵌套压缩包" in skipped["docs/nested.zip"]["reason"]
        assert "文件内容为空" in skipped["docs/empty.md"]["reason"]

        sent = knowledge.requests[-1]["json"]["documents"]
        assert [(item["filename"], item["title"]) for item in sent] == [
            ("report.md", "report.md"),
            ("overview.html", "overview.html"),
        ]
        assert sent[0]["metadata"] == {
            "archive_filename": "bundle.zip",
            "archive_path": "docs/report.md",
        }
        assert sent[1]["metadata"]["archive_path"] == "slides/overview.html"
        assert sent[0]["content_base64"] == base64.b64encode(
            "# 中试报告\n\n磷酸锰铁锂正极材料。\n".encode()
        ).decode("ascii")

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("archive_name", ["bundle.tar.gz", "bundle.tgz"])
    def test_uploads_tar_gz_and_tgz_archives(
        self, knowledge: FakeKnowledgeService, archive_name: str
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.tar_gz_bytes(
            [
                self.tar_file("docs/report.md", "# 中试报告\n\n磷酸锰铁锂正极材料。\n".encode()),
                self.tar_file("notes.txt", b"plain text"),
            ]
        )

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename=archive_name, content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 200
        body = response.json()
        assert body["archive"] == {"filename": archive_name, "kind": "tar.gz"}
        assert [item["filename"] for item in body["documents"]] == ["report.md"]
        assert body["documents"][0]["title"] == "report.md"
        assert body["skipped"] == [
            {
                "path": "notes.txt",
                "filename": "notes.txt",
                "reason": (
                    "不支持的文件格式：.txt"
                    "（支持 PDF、Word（.docx）、Excel（.xlsx/.xlsm）、Markdown、HTML）"
                ),
            }
        ]
        sent = knowledge.requests[-1]["json"]["documents"]
        assert sent[0]["metadata"]["archive_path"] == "docs/report.md"

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("member", ["../evil.md", "docs/../../evil.md"])
    def test_rejects_zip_path_traversal(
        self, knowledge: FakeKnowledgeService, member: str
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes({member: "# 恶意文档\n\n正文".encode()})

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"
        assert "路径穿越" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_rejects_tar_gz_path_traversal(self, knowledge: FakeKnowledgeService) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.tar_gz_bytes(
            [self.tar_file("../evil.md", "# 恶意文档\n\n正文".encode())]
        )

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.tar.gz", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        assert "路径穿越" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_rejects_absolute_paths(self, knowledge: FakeKnowledgeService) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        zip_archive = self.zip_bytes({"/etc/evil.md": b"# evil\n\nbody"})
        tar_archive = self.tar_gz_bytes([self.tar_file("/etc/evil.md", b"# evil\n\nbody")])

        for filename, content in (("zip.zip", zip_archive), ("bundle.tar.gz", tar_archive)):
            response = self.upload_archive(
                client, tenant_id=tenant.id, filename=filename, content=content,
                corpus_name="企业研发报告",
            )
            assert response.status_code == 400, filename
            assert "绝对路径" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_rejects_symbolic_links(self, knowledge: FakeKnowledgeService) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        link_info = zipfile.ZipInfo("docs/link.md")
        link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zip_archive = self.zip_bytes([(link_info, b"/etc/passwd")])
        tar_archive = self.tar_gz_bytes(
            [
                self.tar_file(
                    "docs/link.md", b"", type=tarfile.SYMTYPE, linkname="/etc/passwd", size=0
                )
            ]
        )

        for filename, content in (("bundle.zip", zip_archive), ("bundle.tar.gz", tar_archive)):
            response = self.upload_archive(
                client, tenant_id=tenant.id, filename=filename, content=content,
                corpus_name="企业研发报告",
            )
            assert response.status_code == 400, filename
            assert "符号链接" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(ADMIN_ARCHIVE_MAX_FILES=2)
    def test_rejects_archive_with_too_many_files(self, knowledge: FakeKnowledgeService) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes(
            {
                "a.md": b"# a\n\nbody",
                "b.md": b"# b\n\nbody",
                "c.md": b"# c\n\nbody",
            }
        )

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        assert "文件数超过上限 2" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(ADMIN_ARCHIVE_MAX_FILE_BYTES=64)
    def test_rejects_member_over_single_file_limit(self, knowledge: FakeKnowledgeService) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes({"docs/report.md": b"# report\n\n" + b"x" * 200})

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        assert "单个文件大小超过上限 64 字节" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(ADMIN_ARCHIVE_MAX_BYTES=128)
    def test_rejects_archive_over_whole_archive_size_limit(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes({"docs/report.md": b"# report\n\n" + os.urandom(512)})

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        assert "压缩包大小超过上限 128 字节" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(ADMIN_ARCHIVE_MAX_EXTRACTED_BYTES=100)
    def test_rejects_archive_over_total_extracted_size_limit(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes(
            {
                "a.md": b"# a\n\n" + os.urandom(60),
                "b.md": b"# b\n\n" + os.urandom(60),
            }
        )

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        assert "解压总量超过上限 100 字节" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_rejects_zip_member_compression_ratio_bomb(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        bomb = zipfile.ZipInfo("docs/bomb.md")
        bomb.compress_type = zipfile.ZIP_DEFLATED
        noise = zipfile.ZipInfo("noise.md")
        archive = self.zip_bytes([(bomb, b"\0" * 300_000), (noise, os.urandom(200_000))])

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        assert "压缩比" in response.json()["message"]
        assert "docs/bomb.md" in response.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_rejects_tar_gz_whole_archive_compression_ratio_bomb(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.tar_gz_bytes(
            [self.tar_file("docs/bomb.md", b"\0" * 500_000)]
        )

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.tar.gz", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        message = response.json()["message"]
        assert "压缩比" in message
        assert "整包" in message
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_archive_titles_default_to_filename_and_can_be_overridden(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes(
            {
                "a/report.md": b"# a\n\nbody a",
                "b/report.md": b"# b\n\nbody b",
                "c/unique.html": b"<html><body><p>unique</p></body></html>",
            }
        )

        response = self.upload_archive(
            client,
            tenant_id=tenant.id,
            filename="bundle.zip",
            content=archive,
            corpus_name="企业研发报告",
            title_overrides=json.dumps(
                {"a/report.md": "一季度报告", "c/unique.html": "年度总结"}
            ),
        )
        assert response.status_code == 200
        documents = response.json()["documents"]
        assert [item["filename"] for item in documents].count("report.md") == 2
        assert {item["title"] for item in documents} == {
            "一季度报告",
            "b/report",
            "年度总结",
        }
        sent = knowledge.requests[-1]["json"]["documents"]
        assert {item["metadata"]["archive_path"]: item["title"] for item in sent} == {
            "a/report.md": "一季度报告",
            "b/report.md": "b/report",
            "c/unique.html": "年度总结",
        }

    @pytest.mark.django_db(databases=["default", "session"])
    def test_archive_without_supported_documents_is_rejected_with_skip_reasons(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        archive = self.zip_bytes({"docs/notes.txt": b"plain text", "photos/pic.jpg": b"\xff\xd8"})

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 400
        message = response.json()["message"]
        assert "没有可录入的受支持文档" in message
        assert "docs/notes.txt" in message
        assert "不支持的文件格式：.txt" in message
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_rejects_malformed_archive_and_invalid_title_overrides(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()
        malformed = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=b"not a zip",
            corpus_name="企业研发报告",
        )
        assert malformed.status_code == 400
        assert "无法读取压缩包" in malformed.json()["message"]

        archive = self.zip_bytes({"a.md": b"# a\n\nbody"})
        bad_overrides = self.upload_archive(
            client, tenant_id=tenant.id, filename="bundle.zip", content=archive,
            corpus_name="企业研发报告", title_overrides="not-json",
        )
        assert bad_overrides.status_code == 400
        assert "标题覆盖" in bad_overrides.json()["message"]
        assert knowledge.requests == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_single_document_upload_reports_no_archive_fields(
        self, knowledge: FakeKnowledgeService
    ) -> None:
        tenant = self.create_tenant()
        client = self.login_admin()

        response = self.upload_archive(
            client, tenant_id=tenant.id, filename="report.md", content=MARKDOWN,
            corpus_name="企业研发报告",
        )
        assert response.status_code == 200
        body = response.json()
        assert body["archive"] is None
        assert body["skipped"] == []
        assert body["documents"][0]["filename"] == "report.md"


class TestArchiveSafetyLimits:
    def test_default_limits_match_the_admin_archive_safety_boundary(self) -> None:
        limits = ArchiveLimits()
        assert limits.max_archive_bytes == 200 * 1024 * 1024
        assert limits.max_extracted_bytes == 1024 * 1024 * 1024
        assert limits.max_file_count == 500
        assert limits.max_file_bytes == 100 * 1024 * 1024
        assert limits.max_compression_ratio == 100
        assert settings.ADMIN_ARCHIVE_MAX_BYTES == 200 * 1024 * 1024
        assert settings.ADMIN_ARCHIVE_MAX_EXTRACTED_BYTES == 1024 * 1024 * 1024
        assert settings.ADMIN_ARCHIVE_MAX_FILES == 500
        assert settings.ADMIN_ARCHIVE_MAX_FILE_BYTES == 100 * 1024 * 1024
        assert settings.ADMIN_ARCHIVE_MAX_COMPRESSION_RATIO == 100

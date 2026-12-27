from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import AuditLog as AuditLogRow
from application.artifact.export import ExperimentPlanDocument, ExportFormat
from application.artifact.model import Artifact, InvalidArtifactInput
from application.artifact.use_case import RecordArtifact
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from docx import Document
from minio.error import S3Error
from testsupport.historical_stage_fixture import HistoricalStageFixture

COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
]

PLAN_PAYLOAD = {
    "template_id": "electrolyte_preparation",
    "template_name": "电解液配制实验方案",
    "template_version": 2,
    "title": "实验方案：高镍三元电解液候选配方 A",
    "objective": "验证候选配方在高镍三元正极体系中的成膜与循环性能",
    "sections": [
        {"title": "实验目的", "content": "验证候选配方在高镍三元正极体系中的成膜与循环性能"},
        {
            "title": "配方组成",
            "content": (
                "配方名称：高镍三元电解液候选配方 A\n"
                "碳酸乙烯酯（溶剂，30%）；六氟磷酸锂（锂盐，20%）"
            ),
        },
        {"title": "质量检验", "content": "成品水分应不高于 20 ppm，外观澄清无悬浮物。"},
    ],
    "steps": [
        {
            "order": 1,
            "title": "原料准备与称量",
            "description": "按物料清单称量高镍三元电解液候选配方 A 的各组分，配制总量 100 g。",
            "duration_min": 30,
        },
        {
            "order": 2,
            "title": "水分与电导率检测",
            "description": "使用卡尔费休水分仪检测成品水分。",
            "duration_min": 15,
        },
    ],
    "bill_of_materials": [
        {
            "name": "碳酸乙烯酯",
            "role": "溶剂",
            "ratio": 0.3,
            "amount": 30.0,
            "unit": "g",
            "note": "",
        },
        {
            "name": "六氟磷酸锂",
            "role": "锂盐",
            "ratio": 0.2,
            "amount": 20.0,
            "unit": "g",
            "note": "",
        },
    ],
    "params": {"formulation_name": "高镍三元电解液候选配方 A", "batch_size_g": 100},
    "evidence_refs": ["P-1"],
}


class FakeArtifactStore:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.objects[key] = (data, content_type)

    def get(self, key: str) -> bytes:
        return self.objects[key][0]

    def exists(self, key: str) -> bool:
        return key in self.objects

    def content_type(self, key: str) -> str:
        return self.objects[key][1]


class UnavailableMinioClient:
    def bucket_exists(self, bucket: str) -> bool:
        raise ConnectionError("minio unavailable")

    def make_bucket(self, bucket: str) -> None:
        raise ConnectionError("minio unavailable")

    def put_object(self, *args, **kwargs):
        raise ConnectionError("minio unavailable")

    def stat_object(self, bucket: str, key: str):
        raise ConnectionError("minio unavailable")

    def get_object(self, bucket: str, key: str):
        raise ConnectionError("minio unavailable")


class MissingObjectMinioClient:
    def stat_object(self, bucket: str, key: str):
        raise S3Error(
            response=None,
            code="NoSuchKey",
            message="Object does not exist",
            resource=f"/{bucket}/{key}",
            request_id="req-1",
            host_id="host-1",
            bucket_name=bucket,
            object_name=key,
        )


class PatchedStore:
    """Artifact store facade whose from_settings() returns an injected test double."""

    def __init__(self, store: FakeArtifactStore) -> None:
        self._store = store

    def from_settings(self) -> FakeArtifactStore:
        return self._store


class TestExperimentPlanExport:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )

    def create_user(self, role: str = "member", tenant: TenantRow | None = None) -> UserRow:
        tenant = tenant or self.create_tenant()
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role=role,
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password("demo1234"),
        )

    def login_client(self, client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    def create_session_row(
        self,
        user: UserRow,
        *,
        legacy: bool = True,
        stage: str = "material",
        depth: int = 0,
        parent_session_id: UUID | None = None,
    ) -> Session:
        session = Session(
            id=uuid4(),
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage=stage if legacy else None,
            kind="legacy_stage" if legacy else "research_task",
            title="高镍三元电解液实验材料编写",
            status="active",
            depth=depth,
            parent_session_id=parent_session_id,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        return session

    def seed_plan_artifact(self, session: Session, artifact_type: str = "experiment_plan"):
        return HistoricalStageFixture(session).artifact(
            session,
            artifact_type=artifact_type,
            title=PLAN_PAYLOAD["title"],
            summary="电解液配制实验方案（v2），含 3 个章节、2 个步骤、2 项物料",
            payload=PLAN_PAYLOAD if artifact_type == "experiment_plan" else {"candidates": []},
        )

    def post_json(self, client: Client, url: str, payload: dict | None = None, **extra):
        return client.post(
            url,
            data=json.dumps(payload or {}),
            content_type="application/json",
            **extra,
        )

    def patch_store(self, store: FakeArtifactStore):
        return patch("adapter.web.views.MinioArtifactStore", PatchedStore(store))

    def test_export_format_object_key_and_filename(self) -> None:
        tenant_id, session_id, artifact_id = uuid4(), uuid4(), uuid4()
        key = ExportFormat.object_key(tenant_id, session_id, artifact_id, ExportFormat.DOCX)
        assert key == f"artifacts/{tenant_id}/{session_id}/{artifact_id}/experiment_plan.docx"
        assert ExportFormat.filename(artifact_id, ExportFormat.PDF) == (
            f"experiment-plan-{artifact_id}.pdf"
        )
        assert ExportFormat.parse("DOCX") is ExportFormat.DOCX
        assert ExportFormat.DOCX.content_type.endswith("wordprocessingml.document")
        assert ExportFormat.PDF.content_type == "application/pdf"

    def test_experiment_plan_document_parses_payload_defensively(self) -> None:
        session_id = uuid4()

        artifact = Artifact.create(
            tenant_id=uuid4(),
            session_id=session_id,
            artifact_type="experiment_plan",
            title="实验方案：A",
            summary="摘要",
            payload={
                "template_name": "电解液配制实验方案",
                "template_version": 2,
                "sections": [{"title": "目的", "content": "验证"}, "bad"],
                "steps": [{"title": "称量", "description": "称量组分"}],
                "bill_of_materials": [{"name": "碳酸乙烯酯", "ratio": 0.3, "amount": 30}],
                "evidence_refs": ["P-1", ""],
            },
            now=datetime.now(UTC),
        )
        document = ExperimentPlanDocument.from_artifact(artifact)
        assert document.template_version == 2
        assert [section.title for section in document.sections] == ["目的"]
        assert document.steps[0].order == 1
        assert document.materials[0].amount == 30.0
        assert document.materials[0].unit == "g"
        assert document.evidence_refs == ("P-1",)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_export_experiment_plan_to_docx_and_pdf_and_download(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id, session_id=session.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="实验方案", payload=PLAN_PAYLOAD,
        )
        client = Client()
        self.login_client(client, member)
        store = FakeArtifactStore()
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        with self.patch_store(store):
            docx_response = self.post_json(client, f"{base}/export", {"format": "docx"})
            assert docx_response.status_code == 200, docx_response.content
            docx_export = docx_response.json()["export"]
            expected_key = ExportFormat.object_key(
                session.tenant_id, session.id, artifact.id, ExportFormat.DOCX
            )
            assert docx_export["format"] == "docx"
            assert docx_export["object_key"] == expected_key
            assert docx_export["filename"] == f"experiment-plan-{artifact.id}.docx"
            assert docx_export["size"] > 0
            assert docx_response.json()["artifact"]["object_key"] == expected_key
            row = ArtifactRow.objects.using("session").get(id=artifact.id)
            assert row.object_key == expected_key
            assert store.content_type(expected_key) == ExportFormat.DOCX.content_type
            docx_bytes = store.get(expected_key)
            assert docx_bytes[:2] == b"PK"

            parsed = Document(io.BytesIO(docx_bytes))
            text = "\n".join(paragraph.text for paragraph in parsed.paragraphs)
            assert "实验方案：高镍三元电解液候选配方 A" in text
            assert "实验目的" in text
            assert "质量检验" in text
            assert "原料准备与称量" in text
            assert "预计耗时：30 分钟" in text
            table_text = "\n".join(
                cell.text for table in parsed.tables for row in table.rows for cell in row.cells
            )
            assert "碳酸乙烯酯" in table_text
            assert "30%" in table_text
            assert "六氟磷酸锂" in table_text
            assert "20" in table_text
            assert "P-1" in text

            pdf_response = self.post_json(client, f"{base}/export", {"format": "pdf"})
            assert pdf_response.status_code == 200, pdf_response.content
            pdf_export = pdf_response.json()["export"]
            pdf_key = ExportFormat.object_key(
                session.tenant_id, session.id, artifact.id, ExportFormat.PDF
            )
            assert pdf_export["object_key"] == pdf_key
            assert pdf_export["content_type"] == "application/pdf"
            pdf_bytes = store.get(pdf_key)
            assert pdf_bytes.startswith(b"%PDF-")
            assert pdf_bytes.rstrip().endswith(b"%%EOF")
            assert len(pdf_bytes) > 1000
            assert store.content_type(pdf_key) == "application/pdf"

            # PDF export is deterministic for the same artifact payload.
            again = self.post_json(client, f"{base}/export", {"format": "pdf"})
            assert again.status_code == 200
            assert store.get(pdf_key) == pdf_bytes

            download_docx = client.get(f"{base}/export/docx")
            assert download_docx.status_code == 200, download_docx.content
            assert download_docx["Content-Type"] == ExportFormat.DOCX.content_type
            assert (
                download_docx["Content-Disposition"]
                == f'attachment; filename="experiment-plan-{artifact.id}.docx"'
            )
            assert download_docx.content == docx_bytes

            download_pdf = client.get(f"{base}/export/pdf")
            assert download_pdf.status_code == 200
            assert download_pdf["Content-Type"] == "application/pdf"
            assert download_pdf.content == pdf_bytes

        actions = list(
            AuditLogRow.objects.using("session")
            .filter(resource_id=artifact.id)
            .order_by("created_at")
            .values_list("action", flat=True)
        )
        assert actions.count("artifact.exported") == 3
        assert actions.count("artifact.downloaded") == 2

    @pytest.mark.django_db(databases=["default", "session"])
    def test_download_before_export_returns_404_and_invalid_format_returns_400(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id, session_id=session.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="实验方案", payload=PLAN_PAYLOAD,
        )
        client = Client()
        self.login_client(client, member)
        store = FakeArtifactStore()
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        with self.patch_store(store):
            missing = client.get(f"{base}/export/docx")
            assert missing.status_code == 404
            assert missing.json()["code"] == "NOT_FOUND"
            bad_format = self.post_json(client, f"{base}/export", {"format": "xlsx"})
            assert bad_format.status_code == 400
            assert bad_format.json()["code"] == "INVALID_INPUT"
            missing_format = self.post_json(client, f"{base}/export", {})
            assert missing_format.status_code == 400
            bad_download = client.get(f"{base}/export/xlsx")
            assert bad_download.status_code == 400
            assert store.objects == {}

    @pytest.mark.django_db(databases=["default", "session"])
    def test_storage_outage_returns_503_instead_of_404(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id, session_id=session.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="实验方案", payload=PLAN_PAYLOAD,
        )
        client = Client()
        self.login_client(client, member)
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        with patch("adapter.storage.minio.Minio") as minio_cls:
            minio_cls.return_value = UnavailableMinioClient()
            download = client.get(f"{base}/export/docx")
            assert download.status_code == 503, download.content
            assert download.json()["code"] == "UPSTREAM_UNAVAILABLE"
            export = self.post_json(client, f"{base}/export", {"format": "docx"})
            assert export.status_code == 503, export.content
            assert export.json()["code"] == "UPSTREAM_UNAVAILABLE"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_download_returns_404_when_export_object_is_missing(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id, session_id=session.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="实验方案", payload=PLAN_PAYLOAD,
        )
        client = Client()
        self.login_client(client, member)
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        with patch("adapter.storage.minio.Minio") as minio_cls:
            minio_cls.return_value = MissingObjectMinioClient()
            response = client.get(f"{base}/export/docx")
        assert response.status_code == 404, response.content
        assert response.json()["code"] == "NOT_FOUND"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_export_rbac_tenant_isolation_and_artifact_type_checks(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        other_member = self.create_user("member", tenant)
        viewer = self.create_user("viewer", tenant)
        outsider = self.create_user("member")
        session = self.create_session_row(member, legacy=False)
        artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id, session_id=session.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="实验方案", payload=PLAN_PAYLOAD,
        )
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"
        store = FakeArtifactStore()

        with self.patch_store(store):
            other_client = Client()
            self.login_client(other_client, other_member)
            exported = self.post_json(other_client, f"{base}/export", {"format": "docx"})
            assert exported.status_code == 403
            assert other_client.get(f"{base}/export/docx").status_code == 403

            outsider_client = Client()
            self.login_client(outsider_client, outsider)
            exported = self.post_json(outsider_client, f"{base}/export", {"format": "docx"})
            assert exported.status_code == 404
            assert outsider_client.get(f"{base}/export/docx").status_code == 404

            viewer_client = Client()
            self.login_client(viewer_client, viewer)
            exported = self.post_json(viewer_client, f"{base}/export", {"format": "docx"})
            assert exported.status_code == 403

            member_client = Client()
            self.login_client(member_client, member)
            exported = self.post_json(member_client, f"{base}/export", {"format": "docx"})
            assert exported.status_code == 200

            # A viewer who owns a session may download an already-exported file (read-only).
            viewer_session = self.create_session_row(viewer, legacy=False)
            viewer_artifact = self.seed_plan_artifact(viewer_session)
            viewer_key = ExportFormat.object_key(
                viewer_session.tenant_id, viewer_session.id, viewer_artifact.id, ExportFormat.DOCX
            )
            store.put(viewer_key, b"PK-fake-docx", ExportFormat.DOCX.content_type)
            viewer_download = viewer_client.get(
                f"/api/sessions/{viewer_session.id}/artifacts/{viewer_artifact.id}/export/docx"
            )
            assert viewer_download.status_code == 200
            assert viewer_download.content == b"PK-fake-docx"
            assert (
                self.post_json(
                    viewer_client,
                    f"/api/sessions/{viewer_session.id}/artifacts/{viewer_artifact.id}/export",
                    {"format": "docx"},
                ).status_code
                == 403
            )

            unknown = f"/api/sessions/{session.id}/artifacts/{uuid4()}"
            exported = self.post_json(member_client, f"{unknown}/export", {"format": "docx"})
            assert exported.status_code == 404
            assert member_client.get(f"{unknown}/export/docx").status_code == 404

            molecule_artifact = self.seed_plan_artifact(
                session, artifact_type="molecule_candidates"
            )
            molecule_base = f"/api/sessions/{session.id}/artifacts/{molecule_artifact.id}"
            unsupported = self.post_json(
                member_client, f"{molecule_base}/export", {"format": "docx"}
            )
            assert unsupported.status_code == 400
            assert unsupported.json()["code"] == "INVALID_INPUT"
            assert member_client.get(f"{molecule_base}/export/docx").status_code == 400

            anonymous = Client()
            exported = self.post_json(anonymous, f"{base}/export", {"format": "docx"})
            assert exported.status_code == 401
            assert anonymous.get(f"{base}/export/docx").status_code == 401

    @pytest.mark.django_db(databases=["default", "session"])
    def test_end_to_end_formulation_to_material_plan_export_in_one_research_task(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        task = self.create_session_row(member, legacy=False)
        client = Client()
        self.login_client(client, member)

        formulation = HistoricalStageFixture(task).artifact(
            task, artifact_type="formulation_candidates",
            title="高镍三元电解液候选配方 A",
            payload={
                "candidates": [{"components": COMPONENTS, "validation_report": {"passed": True}}]
            },
        )
        plan_artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=tenant.id, session_id=task.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="电解液配制实验方案（v2），含 3 个章节、2 个步骤、2 项物料",
            payload=PLAN_PAYLOAD, refs=[str(formulation.id)],
        )
        assert plan_artifact.revision == 1
        assert plan_artifact.refs == [str(formulation.id)]
        store = FakeArtifactStore()
        with self.patch_store(store):
            exported = self.post_json(
                client, f"/api/sessions/{task.id}/artifacts/{plan_artifact.id}/export",
                {"format": "docx"},
            )
            assert exported.status_code == 200, exported.content
            download = client.get(
                f"/api/sessions/{task.id}/artifacts/{plan_artifact.id}/export/docx"
            )
            assert download.status_code == 200
            parsed = Document(io.BytesIO(download.content))
            text = "\n".join(paragraph.text for paragraph in parsed.paragraphs)
            assert "高镍三元电解液候选配方 A" in text
            table_text = "\n".join(
                cell.text for table in parsed.tables for row in table.rows for cell in row.cells
            )
            assert "碳酸乙烯酯" in table_text
            assert "六氟磷酸锂" in table_text

    @pytest.mark.django_db(databases=["default", "session"])
    def test_edit_plan_title_updates_authoritative_title_and_export(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id, session_id=session.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="实验方案", payload=PLAN_PAYLOAD,
        )
        client = Client()
        self.login_client(client, member)
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"
        edited_payload = json.loads(json.dumps(PLAN_PAYLOAD))
        edited_payload["title"] = "实验方案：修订版高镍三元电解液"
        response = client.patch(
            base,
            data=json.dumps({"action": "edit", "payload": edited_payload}),
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
        body = response.json()["artifact"]
        assert body["title"] == "实验方案：修订版高镍三元电解液"
        assert body["payload"]["title"] == "实验方案：修订版高镍三元电解液"
        revision_id = UUID(body["id"])
        revision_base = f"/api/sessions/{session.id}/artifacts/{revision_id}"
        row = ArtifactRow.objects.using("session").get(id=artifact.id)
        assert row.title == PLAN_PAYLOAD["title"]
        revision_row = ArtifactRow.objects.using("session").get(id=revision_id)
        assert revision_row.title == "实验方案：修订版高镍三元电解液"

        empty_title = {**edited_payload, "title": "   "}
        rejected = client.patch(
            revision_base,
            data=json.dumps({"action": "edit", "payload": empty_title}),
            content_type="application/json",
        )
        assert rejected.status_code == 400

        store = FakeArtifactStore()
        with self.patch_store(store):
            exported = self.post_json(client, f"{revision_base}/export", {"format": "docx"})
            assert exported.status_code == 200, exported.content
            parsed = Document(io.BytesIO(store.get(exported.json()["export"]["object_key"])))
        text = "\n".join(paragraph.text for paragraph in parsed.paragraphs)
        assert "实验方案：修订版高镍三元电解液" in text
        assert "实验方案：高镍三元电解液候选配方 A" not in text

    def test_experiment_plan_document_rejects_invalid_steps(self) -> None:
        artifact = Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type="experiment_plan",
            title="实验方案：A",
            summary="摘要",
            payload={**PLAN_PAYLOAD, "steps": ["bad"]},
            now=datetime.now(UTC),
        )
        with pytest.raises(InvalidArtifactInput):
            ExperimentPlanDocument.from_artifact(artifact)

        negative = Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type="experiment_plan",
            title="实验方案：A",
            summary="摘要",
            payload={
                **PLAN_PAYLOAD,
                "steps": [{**PLAN_PAYLOAD["steps"][0], "duration_min": -5}],
            },
            now=datetime.now(UTC),
        )
        with pytest.raises(InvalidArtifactInput):
            ExperimentPlanDocument.from_artifact(negative)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_export_rejects_stored_artifact_with_invalid_steps(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id, session_id=session.id, artifact_id=uuid4(),
            artifact_type="experiment_plan", title=PLAN_PAYLOAD["title"],
            summary="实验方案", payload=PLAN_PAYLOAD,
        )
        ArtifactRow.objects.using("session").filter(id=artifact.id).update(
            payload={**PLAN_PAYLOAD, "steps": [{"order": 1, "title": "称量"}]}
        )
        client = Client()
        self.login_client(client, member)
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"
        store = FakeArtifactStore()
        with self.patch_store(store):
            response = self.post_json(client, f"{base}/export", {"format": "docx"})
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"
        assert store.objects == {}

    def test_experiment_plan_document_keeps_all_legal_sections_steps_and_materials(self) -> None:
        payload = json.loads(json.dumps(PLAN_PAYLOAD))
        payload["bill_of_materials"].append(
            {
                "name": "碳酸甲乙酯",
                "role": "溶剂",
                "ratio": 0.5,
                "amount": 50.0,
                "unit": "g",
                "note": "补加",
            }
        )
        artifact = Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type="experiment_plan",
            title="实验方案：A",
            summary="摘要",
            payload=payload,
            now=datetime.now(UTC),
        )
        document = ExperimentPlanDocument.from_artifact(artifact)
        assert [section.title for section in document.sections] == [
            "实验目的",
            "配方组成",
            "质量检验",
        ]
        assert [step.title for step in document.steps] == [
            "原料准备与称量",
            "水分与电导率检测",
        ]
        assert [material.name for material in document.materials] == [
            "碳酸乙烯酯",
            "六氟磷酸锂",
            "碳酸甲乙酯",
        ]
        assert [material.ratio for material in document.materials] == [0.3, 0.2, 0.5]

    def test_experiment_plan_document_rejects_unexportable_material_entries(self) -> None:
        artifact = Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type="experiment_plan",
            title="实验方案：A",
            summary="摘要",
            payload={
                **PLAN_PAYLOAD,
                "bill_of_materials": [
                    {"name": "碳酸乙烯酯", "ratio": 0.3, "amount": 30, "unit": "g"},
                    {"name": None, "ratio": 0.2, "amount": 20, "unit": "g"},
                ],
            },
            now=datetime.now(UTC),
        )
        with pytest.raises(InvalidArtifactInput) as captured:
            ExperimentPlanDocument.from_artifact(artifact)
        assert captured.value.details()["violations"][0]["path"] == "bill_of_materials[1].name"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_export_rejects_non_compliant_or_unparseable_materials_without_writing(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        client = Client()
        self.login_client(client, member)
        store = FakeArtifactStore()
        cases = [
            (
                {
                    **PLAN_PAYLOAD,
                    "bill_of_materials": [
                        {
                            "name": "碳酸乙烯酯",
                            "role": "溶剂",
                            "ratio": 1.5,
                            "amount": 30,
                            "unit": "g",
                        }
                    ],
                },
                "bill_of_materials[0].ratio",
            ),
            (
                {
                    **PLAN_PAYLOAD,
                    "bill_of_materials": [
                        {
                            "name": 7,
                            "role": "溶剂",
                            "ratio": 0.3,
                            "amount": 30,
                            "unit": "g",
                        }
                    ],
                },
                "bill_of_materials[0].name",
            ),
        ]
        for payload, path in cases:
            artifact = RecordArtifact(DjangoArtifactRepository()).execute(
                tenant_id=session.tenant_id,
                session_id=session.id,
                artifact_id=uuid4(),
                artifact_type="experiment_plan",
                title=PLAN_PAYLOAD["title"],
                summary="实验方案",
                payload=payload,
            )
            base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"
            with self.patch_store(store):
                response = self.post_json(client, f"{base}/export", {"format": "docx"})
            assert response.status_code == 400, response.content
            body = response.json()
            assert body["code"] == "INVALID_INPUT"
            assert body["details"]["violations"][0]["path"] == path
            assert store.objects == {}
            assert ArtifactRow.objects.using("session").get(id=artifact.id).object_key is None

from __future__ import annotations

import base64
import io
import json
import re
import zlib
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
from application.artifact.export import ExperimentPlanningReportDocument, ExportFormat
from application.artifact.model import Artifact, InvalidArtifactInput
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from docx import Document
from sextans.contracts import ValidationReport

PLANNING_TYPE = "experiment_planning_report"
FORBIDDEN_COPY_TOKENS = ("MCP", "planning", "numerics", "Bash", "solve_model", "Agent", "Skill")


class PlanningArtifactSeeder:
    def valid_payload(self) -> dict:
        return {
            "goal": "优化目标催化吸附自由能接近 4.2 eV 并评估实验可行性",
            "model_rationale": (
                "采用显式位点吸附模型，参数与指标均来自当前会话已完成的正式数值求解。"
            ),
            "parameters": {"temperature_k": 298.15, "pressure_bar": 1.0},
            "quoted_metrics": [
                {
                    "name": "吸附自由能",
                    "metric_key": "ads_gibbs",
                    "value": 4.21,
                    "unit": "eV",
                    "run_id": "run-1001",
                    "tool_call_id": "tc-solve-1001",
                }
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-solve-1001",
                    "run_id": "run-1001",
                    "purpose": "提供目标吸附自由能的正式求解结果",
                }
            ],
            "objective_constraints": [
                {
                    "name": "目标吸附自由能",
                    "metric_key": "ads_gibbs",
                    "target": 4.2,
                    "tolerance": 0.1,
                }
            ],
            "sections": [
                {
                    "key": "objective",
                    "title": "研究目标与假设",
                    "content": "验证吸附自由能是否落在用户给定的目标容差窗口内。",
                },
                {
                    "key": "plan",
                    "title": "验证实验步骤建议",
                    "content": "保持模型参数不变，在相同条件下复核表面覆盖度敏感性。",
                },
            ],
        }

    def bound_report(self, artifact_id: UUID, payload: dict) -> ValidationReport:
        report = ValidationReport(
            validation_id=str(uuid4()),
            domain=PLANNING_TYPE,
            status="passed_with_warnings",
            scope={
                "domain": "实验规划报告",
                "covered": ["引用记录来自当前会话正式求解", "引用指标与求解实测值一致"],
                "limitations": ["核验不证明模型物理假设本身完全正确"],
            },
            input=payload,
            input_hash=ValidationReport.canonical_hash(payload),
            rule_set_version="planning-rules-v1",
            implementation_version="planning-policy-v1",
            warnings=[
                {
                    "code": "extra_check",
                    "kind": "warning",
                    "message": "建议额外核对表面覆盖度敏感性后再安排大规模实验。",
                    "input_ref": "sections.plan",
                }
            ],
        )
        return report.bind_artifact(str(artifact_id), payload)

    def create_artifact(
        self, session: Session, payload: dict | None = None
    ) -> Artifact:
        artifact_id = uuid4()
        data = payload if payload is not None else self.valid_payload()
        report = self.bound_report(artifact_id, data)
        return DjangoArtifactRepository().add(
            Artifact.create(
                tenant_id=session.tenant_id,
                session_id=session.id,
                artifact_type=PLANNING_TYPE,
                title="实验规划报告",
                summary="已核对正式求解证据的实验规划摘要",
                payload=data,
                artifact_id=artifact_id,
                now=datetime.now(UTC),
                validation_state="verified",
                validation_report=report.model_dump(mode="json"),
            )
        )


seeder = PlanningArtifactSeeder()


class TestPlanningArtifactDecision:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_model_decide_forbids_edit_but_allows_confirm_and_reject(self) -> None:
        session = self._make_session()
        artifact = seeder.create_artifact(session)
        now = datetime.now(UTC)
        with pytest.raises(InvalidArtifactInput) as captured:
            artifact.decide("edit", seeder.valid_payload(), now)
        assert "不支持编辑" in str(captured.value)
        for token in FORBIDDEN_COPY_TOKENS:
            assert token not in str(captured.value)

        confirmed = artifact.decide("confirm", None, now)
        assert confirmed.status == "approved"
        rejected = artifact.decide("reject", None, now)
        assert rejected.status == "rejected"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_api_edit_rejected_and_confirm_reject_work_without_revision_rows(self) -> None:
        session = self._make_session()
        user = UserRow.objects.using("default").get(id=session.user_id)
        client = Client()
        self._login(client, user)
        base_url = f"/api/sessions/{session.id}/artifacts"

        edit_target = seeder.create_artifact(session)
        edited = seeder.valid_payload()
        edited["goal"] = "用户试图直接改写报告目标"
        resp = client.patch(
            f"{base_url}/{edit_target.id}",
            data=json.dumps({"action": "edit", "payload": edited}),
            content_type="application/json",
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "INVALID_INPUT"
        assert "不支持编辑" in body["message"]
        for token in FORBIDDEN_COPY_TOKENS:
            assert token not in body["message"]
        assert ArtifactRow.objects.using("session").filter(session_id=session.id).count() == 1
        original_row = ArtifactRow.objects.using("session").get(id=edit_target.id)
        assert original_row.revision == 1 and original_row.status == "pending_review"
        assert not AuditLogRow.objects.using("session").filter(
            tenant_id=session.tenant_id, action="artifact.edited"
        ).exists()

        confirm_target = seeder.create_artifact(session)
        rejected_target = seeder.create_artifact(session)
        ok_confirm = client.patch(
            f"{base_url}/{confirm_target.id}",
            data=json.dumps({"action": "confirm"}),
            content_type="application/json",
        )
        assert ok_confirm.status_code == 200, ok_confirm.content
        assert ok_confirm.json()["artifact"]["status"] == "approved"
        assert ok_confirm.json()["artifact"]["id"] == str(confirm_target.id)

        ok_reject = client.patch(
            f"{base_url}/{rejected_target.id}",
            data=json.dumps({"action": "reject"}),
            content_type="application/json",
        )
        assert ok_reject.status_code == 200, ok_reject.content
        assert ok_reject.json()["artifact"]["status"] == "rejected"
        assert ArtifactRow.objects.using("session").filter(session_id=session.id).count() == 3
        actions = set(
            AuditLogRow.objects.using("session")
            .filter(tenant_id=session.tenant_id)
            .values_list("action", flat=True)
        )
        assert "artifact.confirmed" in actions and "artifact.rejected" in actions
        assert "artifact.edited" not in actions

    def _make_session(self) -> Session:
        tenant = TenantRow.objects.using("default").create(
            name="规划确认租户", slug=f"pd-{uuid4().hex[:8]}"
        )
        user = UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"pu-{uuid4().hex[:8]}",
            role="member",
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password("demo1234"),
        )
        domain_session = Session(
            id=uuid4(),
            tenant_id=tenant.id,
            user_id=user.id,
            stage=None,
            kind="research_task",
            title="规划报告确认测试",
            status="active",
            depth=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        DjangoSessionRepository().add(domain_session)
        return domain_session

    @staticmethod
    def _login(client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()


class PlanningFakeStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.objects[key] = data

    def get(self, key: str) -> bytes:
        return self.objects[key]

    def exists(self, key: str) -> bool:
        return key in self.objects


class TestPlanningArtifactExport:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_object_key_and_filename_separate_planning_report_from_experiment_plan(self) -> None:
        tenant_id, session_id, artifact_id = uuid4(), uuid4(), uuid4()
        plan_key = ExportFormat.object_key(
            tenant_id, session_id, artifact_id, ExportFormat.DOCX
        )
        report_key = ExportFormat.object_key(
            tenant_id, session_id, artifact_id, ExportFormat.DOCX, PLANNING_TYPE
        )
        assert plan_key.endswith(f"/{artifact_id}/experiment_plan.docx")
        assert report_key.endswith(f"/{artifact_id}/experiment_planning_report.docx")
        assert plan_key != report_key
        assert ExportFormat.filename(artifact_id, ExportFormat.PDF) == (
            f"experiment-plan-{artifact_id}.pdf"
        )
        assert ExportFormat.filename(
            artifact_id, ExportFormat.PDF, PLANNING_TYPE
        ) == f"experiment-planning-report-{artifact_id}.pdf"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_export_docx_and_pdf_contain_report_sections_and_metrics_and_download(self) -> None:
        session = self._make_session()
        user = UserRow.objects.using("default").get(id=session.user_id)
        client = Client()
        self._login(client, user)
        artifact = seeder.create_artifact(session)
        payload = artifact.payload
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"
        store = PlanningFakeStore()

        with patch("adapter.web.views.MinioArtifactStore.from_settings", return_value=store):
            docx_resp = client.post(
                f"{base}/export",
                data=json.dumps({"format": "docx"}),
                content_type="application/json",
            )
            assert docx_resp.status_code == 200, docx_resp.content
            docx_export = docx_resp.json()["export"]
            expected_docx_key = (
                f"artifacts/{session.tenant_id}/{session.id}/{artifact.id}/"
                "experiment_planning_report.docx"
            )
            assert docx_export["object_key"] == expected_docx_key
            assert docx_export["filename"] == (
                f"experiment-planning-report-{artifact.id}.docx"
            )
            assert docx_export["content_type"] == (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            )
            assert docx_resp.json()["artifact"]["object_key"] == expected_docx_key

            docx_bytes = store.get(expected_docx_key)
            assert docx_bytes[:2] == b"PK"
            parsed = Document(io.BytesIO(docx_bytes))
            docx_text = "\n".join(
                [p.text for p in parsed.paragraphs]
                + [cell.text for t in parsed.tables for row in t.rows for cell in row.cells]
            )
            self._assert_core_report_text(docx_text, payload)
            for table_header in ("参数", "数值", "单位", "目标值", "容差"):
                assert table_header in docx_text

            pdf_resp = client.post(
                f"{base}/export",
                data=json.dumps({"format": "pdf"}),
                content_type="application/json",
            )
            assert pdf_resp.status_code == 200, pdf_resp.content
            pdf_export = pdf_resp.json()["export"]
            expected_pdf_key = (
                f"artifacts/{session.tenant_id}/{session.id}/{artifact.id}/"
                "experiment_planning_report.pdf"
            )
            assert pdf_export["object_key"] == expected_pdf_key
            assert pdf_export["filename"] == f"experiment-planning-report-{artifact.id}.pdf"
            pdf_bytes = store.get(expected_pdf_key)
            assert pdf_bytes.startswith(b"%PDF-") and pdf_bytes.rstrip().endswith(b"%%EOF")
            pdf_text = self._pdf_text(pdf_bytes)
            self._assert_core_report_text(pdf_text, payload)

            dl_docx = client.get(f"{base}/export/docx")
            assert dl_docx.status_code == 200 and dl_docx.content == docx_bytes
            disposition = dl_docx["Content-Disposition"]
            assert f"experiment-planning-report-{artifact.id}.docx" in disposition
            dl_pdf = client.get(f"{base}/export/pdf")
            assert dl_pdf.status_code == 200 and dl_pdf.content == pdf_bytes

        actions = set(
            AuditLogRow.objects.using("session")
            .filter(resource_id=artifact.id)
            .values_list("action", flat=True)
        )
        assert "artifact.exported" in actions and "artifact.downloaded" in actions

    @pytest.mark.django_db(databases=["default", "session"])
    def test_export_rejects_invalid_stored_payload_without_writing_object(self) -> None:
        session = self._make_session()
        user = UserRow.objects.using("default").get(id=session.user_id)
        client = Client()
        self._login(client, user)
        artifact = seeder.create_artifact(session)
        invalid_payload = {**artifact.payload, "quoted_metrics": []}
        ArtifactRow.objects.using("session").filter(id=artifact.id).update(
            payload=invalid_payload
        )
        reloaded = DjangoArtifactRepository().get(
            session.tenant_id, session.id, artifact.id
        )
        assert reloaded is not None
        with pytest.raises(InvalidArtifactInput):
            ExperimentPlanningReportDocument.from_artifact(reloaded)

        store = PlanningFakeStore()
        base = f"/api/sessions/{session.id}/artifacts/{artifact.id}"
        with patch("adapter.web.views.MinioArtifactStore.from_settings", return_value=store):
            resp = client.post(
                f"{base}/export",
                data=json.dumps({"format": "docx"}),
                content_type="application/json",
            )
            assert resp.status_code == 400
            assert resp.json()["code"] == "INVALID_INPUT"
            assert store.objects == {}

        # Other artifact types remain non-exportable.
        other = ArtifactRow.objects.using("session").create(
            id=uuid4(),
            tenant_id=session.tenant_id,
            session_id=session.id,
            artifact_type="evidence_list",
            title="证据列表",
            summary="",
            payload={},
            refs=[],
            status="pending_review",
            validation_state="unverified",
            revision=1,
            created_at=datetime.now(UTC),
        )
        with patch("adapter.web.views.MinioArtifactStore.from_settings", return_value=store):
            bad_type = client.post(
                f"/api/sessions/{session.id}/artifacts/{other.id}/export",
                data=json.dumps({"format": "pdf"}),
                content_type="application/json",
            )
            assert bad_type.status_code == 400
            assert store.objects == {}

    def _make_session(self) -> Session:
        tenant = TenantRow.objects.using("default").create(
            name="规划导出租户", slug=f"pe-{uuid4().hex[:8]}"
        )
        user = UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"peu-{uuid4().hex[:8]}",
            role="member",
            email=f"{uuid4().hex[:6]}@example.com",
            password_hash=make_password("demo1234"),
        )
        domain_session = Session(
            id=uuid4(),
            tenant_id=tenant.id,
            user_id=user.id,
            stage=None,
            kind="research_task",
            title="规划报告导出测试",
            status="active",
            depth=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        DjangoSessionRepository().add(domain_session)
        return domain_session

    @staticmethod
    def _login(client: Client, user: UserRow) -> None:
        session = client.session
        session["user_id"] = str(user.id)
        session.save()

    @staticmethod
    def _assert_core_report_text(text: str, payload: dict) -> None:
        compact = "".join(text.split())
        assert "实验规划报告" in text
        assert "".join(payload["goal"].split()) in compact
        assert "".join(payload["model_rationale"].split()) in compact
        for value in (
            "temperature_k", "298.15", "pressure_bar", "1", "吸附自由能", "4.21", "eV", "4.2", "0.1"
        ):
            assert value in text
        for section in payload["sections"]:
            assert section["title"] in compact
            assert "".join(section["content"].split()) in compact
        for marker in (
            "目标",
            "模型依据",
            "参数",
            "带警告通过",
            "表面覆盖度敏感性",
            "不证明模型物理假设本身完全正确",
        ):
            assert marker in compact

    @staticmethod
    def _pdf_text(data: bytes) -> str:
        chunks: list[bytes] = []
        for match in re.findall(
            rb"<<[^>]*ASCII85Decode[^>]*>>\s*stream\s*(.*?)endstream", data, re.S
        ):
            chunks.append(zlib.decompress(base64.a85decode(match.strip(), adobe=True)))
        content = b"\n".join(chunks)
        texts: list[str] = []
        for literal in re.findall(rb"\(((?:\\.|[^\\()])*)\)\s*Tj", content):
            raw = re.sub(
                rb"\\([0-7]{1,3}|.)",
                lambda m: (
                    bytes([int(m.group(1), 8)])
                    if m.group(1).isdigit()
                    else {b"n": b"\n", b"r": b"\r", b"t": b"\t"}.get(
                        m.group(1), m.group(1)
                    )
                ),
                literal,
            )
            texts.append(raw.decode("utf-16-be", errors="ignore"))
        return "".join(texts)

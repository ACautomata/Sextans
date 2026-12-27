from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import AuditLog as AuditLogRow
from application.artifact.model import Artifact
from application.artifact.use_case import RecordArtifact
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from testsupport.historical_stage_fixture import HistoricalStageFixture

PLAN_PAYLOAD = {
    "template_id": "electrolyte_preparation",
    "template_name": "电解液配制实验方案",
    "template_version": 2,
    "title": "实验方案：高镍三元电解液候选配方 A",
    "objective": "验证候选配方成膜性能",
    "sections": [{"title": "实验目的", "content": "验证性能"}],
    "steps": [
        {
            "order": 1,
            "title": "原料准备与称量",
            "description": "按物料清单称量各组分。",
            "duration_min": 30,
        }
    ],
    "bill_of_materials": [
        {"name": "碳酸乙烯酯", "role": "溶剂", "ratio": 0.3, "amount": 30, "unit": "g"}
    ],
    "params": {},
    "evidence_refs": [],
}


class TestArtifactApi:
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
        self, user: UserRow, status: str = "active", *, legacy: bool = True
    ) -> Session:
        session = Session(
            id=uuid4(), tenant_id=user.tenant_id, user_id=user.id,
            stage="molecule" if legacy else None,
            kind="legacy_stage" if legacy else "research_task",
            title="会话", status=status, depth=0,
            created_at=datetime.now(UTC), updated_at=datetime.now(UTC),
        )
        if status != "active":
            session = Session(**{**session.__dict__, "status": status})
        DjangoSessionRepository().add(session)
        return session

    def seed_artifact(self, session: Session) -> Artifact:
        return RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id,
            session_id=session.id,
            artifact_id=uuid4(),
            artifact_type="molecule_candidates",
            title="候选分子（2 个）",
            summary="已按 2 个候选分子排序",
            payload={
                "candidates": [
                    {
                        "molecule_id": "M-002",
                        "name": "碳酸乙烯酯",
                        "rank": 1,
                        "rationale": "HOMO 能级 -7.1",
                    },
                ],
                "criteria": {"weights": {"homo_ev": -1.0}, "ranges": {}, "top_k": 10},
            },
        )

    def patch_json(self, client: Client, url: str, payload: dict):
        return client.patch(url, data=json.dumps(payload), content_type="application/json")

    @pytest.mark.django_db(databases=["default", "session"])
    def test_list_artifacts_returns_session_artifacts_for_owner_and_viewer(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        viewer = self.create_user("viewer", tenant)
        session = self.create_session_row(member)
        artifact = HistoricalStageFixture(session).artifact(
            session, title="候选分子（2 个）", summary="已按 2 个候选分子排序",
            payload={"candidates": [{"molecule_id": "M-002", "name": "碳酸乙烯酯"}]},
        )

        client = Client()
        self.login_client(client, member)
        response = client.get(f"/api/sessions/{session.id}/artifacts")
        assert response.status_code == 200
        items = response.json()["artifacts"]
        assert len(items) == 1
        assert items[0]["id"] == str(artifact.id)
        assert items[0]["artifact_type"] == "molecule_candidates"
        assert items[0]["title"] == "候选分子（2 个）"
        assert items[0]["summary"] == "已按 2 个候选分子排序"
        assert items[0]["payload"]["candidates"][0]["molecule_id"] == "M-002"
        assert items[0]["status"] == "pending_review"
        assert items[0]["session_id"] == str(session.id)

        viewer_client = Client()
        self.login_client(viewer_client, viewer)
        viewer_response = viewer_client.get(f"/api/sessions/{session.id}/artifacts")
        assert viewer_response.status_code == 200
        assert [item["id"] for item in viewer_response.json()["artifacts"]] == [str(artifact.id)]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_confirm_edit_and_reject_artifact_persist_decision_and_audit(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = self.seed_artifact(session)
        client = Client()
        self.login_client(client, member)
        url = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        confirmed = self.patch_json(client, url, {"action": "confirm"})
        assert confirmed.status_code == 200
        assert confirmed.json()["artifact"]["status"] == "approved"
        row = ArtifactRow.objects.using("session").get(id=artifact.id)
        assert row.status == "approved"
        assert row.updated_at is not None

        edited_payload = {
            "candidates": [
                {
                    "molecule_id": "M-001",
                    "name": "1,3-丙烷磺酸内酯",
                    "rank": 1,
                    "rationale": "人工调整",
                },
            ],
            "criteria": {"weights": {"homo_ev": -1.0}, "ranges": {}, "top_k": 10},
        }
        edited = self.patch_json(client, url, {"action": "edit", "payload": edited_payload})
        assert edited.status_code == 200
        assert edited.json()["artifact"]["status"] == "pending_review"
        assert edited.json()["artifact"]["payload"] == edited_payload
        row.refresh_from_db(using="session")
        assert row.payload["candidates"][0]["molecule_id"] == "M-002"
        revision_id = edited.json()["artifact"]["id"]
        row = ArtifactRow.objects.using("session").get(id=revision_id)
        assert row.payload["candidates"][0]["molecule_id"] == "M-001"

        rejected = self.patch_json(
            client, f"/api/sessions/{session.id}/artifacts/{revision_id}", {"action": "reject"}
        )
        assert rejected.status_code == 200
        assert rejected.json()["artifact"]["status"] == "rejected"
        row.refresh_from_db(using="session")
        assert row.status == "rejected"

        actions = list(
            AuditLogRow.objects.using("session")
            .filter(resource_id__in=[artifact.id, revision_id])
            .order_by("created_at")
            .values_list("action", flat=True)
        )
        assert actions == ["artifact.confirmed", "artifact.edited", "artifact.rejected"]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_artifact_decision_validates_action_payload_and_ownership(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        other = self.create_user("member", tenant)
        viewer = self.create_user("viewer", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = self.seed_artifact(session)
        url = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        client = Client()
        self.login_client(client, member)
        assert self.patch_json(client, url, {"action": "edit"}).status_code == 400
        assert self.patch_json(client, url, {"action": "approve"}).status_code == 400
        missing = f"/api/sessions/{session.id}/artifacts/{uuid4()}"
        assert self.patch_json(client, missing, {"action": "confirm"}).status_code == 404

        other_client = Client()
        self.login_client(other_client, other)
        assert self.patch_json(other_client, url, {"action": "confirm"}).status_code == 403

        viewer_client = Client()
        self.login_client(viewer_client, viewer)
        assert self.patch_json(viewer_client, url, {"action": "confirm"}).status_code == 403

    def seed_plan_artifact(self, session: Session, payload: dict | None = None) -> Artifact:
        return RecordArtifact(DjangoArtifactRepository()).execute(
            tenant_id=session.tenant_id,
            session_id=session.id,
            artifact_id=uuid4(),
            artifact_type="experiment_plan",
            title="实验方案：高镍三元电解液候选配方 A",
            summary="实验方案摘要",
            payload=json.loads(json.dumps(PLAN_PAYLOAD if payload is None else payload)),
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_edit_and_confirm_reject_negative_or_out_of_range_numbers(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        artifact = self.seed_plan_artifact(session)
        client = Client()
        self.login_client(client, member)
        url = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        def edited(mutate) -> int:
            payload = json.loads(json.dumps(PLAN_PAYLOAD))
            mutate(payload)
            return self.patch_json(client, url, {"action": "edit", "payload": payload}).status_code

        assert edited(lambda p: p["steps"][0].__setitem__("duration_min", -5)) == 400
        assert edited(lambda p: p["steps"][0].__setitem__("duration_min", "slow")) == 400
        assert edited(lambda p: p["bill_of_materials"][0].__setitem__("ratio", -0.1)) == 400
        assert edited(lambda p: p["bill_of_materials"][0].__setitem__("ratio", 1.2)) == 400
        assert edited(lambda p: p["bill_of_materials"][0].__setitem__("amount", -1)) == 400
        row = ArtifactRow.objects.using("session").get(id=artifact.id)
        assert row.status == "pending_review"
        assert row.payload["steps"][0]["duration_min"] == 30

        bad_stored = self.seed_plan_artifact(
            session,
            {
                **PLAN_PAYLOAD,
                "bill_of_materials": [
                    {"name": "碳酸乙烯酯", "ratio": -0.2, "amount": 30, "unit": "g"}
                ],
            },
        )
        blocked = self.patch_json(
            client,
            f"/api/sessions/{session.id}/artifacts/{bad_stored.id}",
            {"action": "confirm"},
        )
        assert blocked.status_code == 400
        assert blocked.json()["code"] == "INVALID_INPUT"

        accepted = self.patch_json(
            client,
            url,
            {
                "action": "edit",
                "payload": {
                    **PLAN_PAYLOAD,
                    "steps": [{**PLAN_PAYLOAD["steps"][0], "duration_min": 0}],
                    "bill_of_materials": [
                        {**PLAN_PAYLOAD["bill_of_materials"][0], "ratio": 0, "amount": 0}
                    ],
                },
            },
        )
        assert accepted.status_code == 200
        assert accepted.json()["artifact"]["status"] == "pending_review"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_artifact_decision_rejected_on_archived_session(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, status="archived", legacy=False)
        artifact = self.seed_artifact(session)
        client = Client()
        self.login_client(client, member)
        response = self.patch_json(
            client,
            f"/api/sessions/{session.id}/artifacts/{artifact.id}",
            {"action": "confirm"},
        )
        assert response.status_code == 409
        assert response.json()["code"] == "CONFLICT"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_non_compliant_plan_reports_field_errors_and_can_be_remediated(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        non_compliant = {
            **PLAN_PAYLOAD,
            "bill_of_materials": [
                {"name": "碳酸乙烯酯", "role": "溶剂", "ratio": 1.2, "amount": 30, "unit": "g"}
            ],
        }
        artifact = self.seed_plan_artifact(session, non_compliant)
        client = Client()
        self.login_client(client, member)
        url = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

        blocked = self.patch_json(client, url, {"action": "confirm"})
        assert blocked.status_code == 400
        body = blocked.json()
        assert body["code"] == "INVALID_INPUT"
        assert body["message"] == "ratio must be <= 1"
        assert body["details"] == {
            "artifact_type": "experiment_plan",
            "violations": [
                {
                    "artifact_type": "experiment_plan",
                    "path": "bill_of_materials[0].ratio",
                    "rule": "maximum",
                    "message": "ratio must be <= 1",
                }
            ],
        }
        row = ArtifactRow.objects.using("session").get(id=artifact.id)
        assert row.status == "pending_review"

        invalid_edit = self.patch_json(
            client,
            url,
            {
                "action": "edit",
                "payload": {
                    **PLAN_PAYLOAD,
                    "bill_of_materials": [
                        {"name": "碳酸乙烯酯", "ratio": -0.2, "amount": 30, "unit": "g"}
                    ],
                },
            },
        )
        assert invalid_edit.status_code == 400
        assert (
            invalid_edit.json()["details"]["violations"][0]["path"]
            == "bill_of_materials[0].ratio"
        )

        fixed = self.patch_json(client, url, {"action": "edit", "payload": PLAN_PAYLOAD})
        assert fixed.status_code == 200, fixed.content
        revision_id = fixed.json()["artifact"]["id"]
        confirmed = self.patch_json(
            client,
            f"/api/sessions/{session.id}/artifacts/{revision_id}",
            {"action": "confirm"},
        )
        assert confirmed.status_code == 200, confirmed.content
        assert confirmed.json()["artifact"]["status"] == "approved"

        rejected = self.patch_json(client, url, {"action": "reject"})
        assert rejected.status_code == 200
        assert rejected.json()["artifact"]["status"] == "rejected"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_legal_three_artifact_types_keep_content_through_edit_and_confirm(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, legacy=False)
        client = Client()
        self.login_client(client, member)
        payloads = {
            "molecule_candidates": {
                "candidates": [
                    {
                        "molecule_id": "M-001",
                        "name": "碳酸乙烯酯",
                        "rank": 1,
                        "score": 0.9,
                        "properties": {"homo_ev": -7.1},
                        "rationale": "成膜性能好",
                    },
                    {
                        "molecule_id": "M-002",
                        "name": "六氟磷酸锂",
                        "rank": 2,
                        "score": 0.8,
                        "properties": {"homo_ev": -7.4},
                        "rationale": "稳定",
                    },
                ],
                "criteria": {
                    "weights": {"homo_ev": -1.0},
                    "ranges": {"homo_ev": {"min": -8, "max": -6}},
                    "top_k": 5,
                },
            },
            "formulation_candidates": {
                "candidates": [
                    {
                        "name": "高镍三元电解液候选配方 A",
                        "components": [
                            {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.3},
                            {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.2},
                        ],
                        "validation_report": {
                            "passed": True,
                            "rules_checked": 2,
                            "errors": 0,
                            "warnings": 0,
                            "findings": [],
                        },
                    }
                ]
            },
            "experiment_plan": PLAN_PAYLOAD,
        }
        for artifact_type, payload in payloads.items():
            artifact = RecordArtifact(DjangoArtifactRepository()).execute(
                tenant_id=session.tenant_id,
                session_id=session.id,
                artifact_id=uuid4(),
                artifact_type=artifact_type,
                title="候选产物",
                summary="摘要",
                payload=json.loads(json.dumps(payload)),
            )
            url = f"/api/sessions/{session.id}/artifacts/{artifact.id}"
            edited_payload = json.loads(json.dumps(payload))
            if artifact_type == "molecule_candidates":
                edited_payload["candidates"][0]["name"] = "碳酸乙烯酯（优选）"
            elif artifact_type == "formulation_candidates":
                edited_payload["candidates"][0]["components"][0]["ratio"] = 0.4
            else:
                edited_payload["title"] = "实验方案：修订版"
            edited = self.patch_json(
                client, url, {"action": "edit", "payload": edited_payload}
            )
            assert edited.status_code == 200, edited.content
            body = edited.json()["artifact"]
            assert body["payload"] == edited_payload
            assert body["status"] == "pending_review"
            revision_url = f"/api/sessions/{session.id}/artifacts/{body['id']}"
            confirmed = self.patch_json(client, revision_url, {"action": "confirm"})
            assert confirmed.status_code == 200, confirmed.content
            assert confirmed.json()["artifact"]["status"] == "approved"
            assert confirmed.json()["artifact"]["payload"] == edited_payload

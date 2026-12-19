from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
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


def create_tenant() -> TenantRow:
    return TenantRow.objects.using("default").create(
        name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
    )


def create_user(role: str = "member", tenant: TenantRow | None = None) -> UserRow:
    tenant = tenant or create_tenant()
    return UserRow.objects.using("default").create(
        tenant=tenant,
        username=f"user-{uuid4().hex[:8]}",
        role=role,
        email=f"{uuid4().hex[:6]}@example.com",
        password_hash=make_password("demo1234"),
    )


def login_client(client: Client, user: UserRow) -> None:
    session = client.session
    session["user_id"] = str(user.id)
    session.save()


def create_session_row(user: UserRow, status: str = "active") -> Session:
    session = Session.create(
        tenant_id=user.tenant_id,
        user_id=user.id,
        stage="molecule",
        title="会话",
        now=datetime.now(UTC),
    )
    if status != "active":
        session = Session(**{**session.__dict__, "status": status})
    DjangoSessionRepository().add(session)
    return session


def seed_artifact(session: Session) -> Artifact:
    from adapter.db.artifact_repository import DjangoArtifactRepository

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


def patch_json(client: Client, url: str, payload: dict):
    return client.patch(url, data=json.dumps(payload), content_type="application/json")


@pytest.mark.django_db(databases=["default", "session"])
def test_list_artifacts_returns_session_artifacts_for_owner_and_viewer() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    viewer = create_user("viewer", tenant)
    session = create_session_row(member)
    artifact = seed_artifact(session)

    client = Client()
    login_client(client, member)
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
    login_client(viewer_client, viewer)
    viewer_response = viewer_client.get(f"/api/sessions/{session.id}/artifacts")
    assert viewer_response.status_code == 200
    assert [item["id"] for item in viewer_response.json()["artifacts"]] == [str(artifact.id)]


@pytest.mark.django_db(databases=["default", "session"])
def test_confirm_edit_and_reject_artifact_persist_decision_and_audit() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    artifact = seed_artifact(session)
    client = Client()
    login_client(client, member)
    url = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

    confirmed = patch_json(client, url, {"action": "confirm"})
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
    edited = patch_json(client, url, {"action": "edit", "payload": edited_payload})
    assert edited.status_code == 200
    assert edited.json()["artifact"]["status"] == "approved"
    assert edited.json()["artifact"]["payload"] == edited_payload
    row.refresh_from_db(using="session")
    assert row.payload["candidates"][0]["molecule_id"] == "M-001"

    rejected = patch_json(client, url, {"action": "reject"})
    assert rejected.status_code == 200
    assert rejected.json()["artifact"]["status"] == "rejected"
    row.refresh_from_db(using="session")
    assert row.status == "rejected"

    actions = list(
        AuditLogRow.objects.using("session")
        .filter(resource_id=artifact.id)
        .order_by("created_at")
        .values_list("action", flat=True)
    )
    assert actions == ["artifact.confirmed", "artifact.edited", "artifact.rejected"]


@pytest.mark.django_db(databases=["default", "session"])
def test_artifact_decision_validates_action_payload_and_ownership() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    other = create_user("member", tenant)
    viewer = create_user("viewer", tenant)
    session = create_session_row(member)
    artifact = seed_artifact(session)
    url = f"/api/sessions/{session.id}/artifacts/{artifact.id}"

    client = Client()
    login_client(client, member)
    assert patch_json(client, url, {"action": "edit"}).status_code == 400
    assert patch_json(client, url, {"action": "approve"}).status_code == 400
    missing = f"/api/sessions/{session.id}/artifacts/{uuid4()}"
    assert patch_json(client, missing, {"action": "confirm"}).status_code == 404

    other_client = Client()
    login_client(other_client, other)
    assert patch_json(other_client, url, {"action": "confirm"}).status_code == 403

    viewer_client = Client()
    login_client(viewer_client, viewer)
    assert patch_json(viewer_client, url, {"action": "confirm"}).status_code == 403


@pytest.mark.django_db(databases=["default", "session"])
def test_artifact_decision_rejected_on_archived_session() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member, status="archived")
    artifact = seed_artifact(session)
    client = Client()
    login_client(client, member)
    response = patch_json(
        client,
        f"/api/sessions/{session.id}/artifacts/{artifact.id}",
        {"action": "confirm"},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "CONFLICT"

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.db.session.models import HandoffDocument as HandoffDocumentRow
from adapter.db.session.models import Message as MessageRow
from adapter.db.session.models import OutboxEvent as OutboxEventRow
from adapter.db.session.models import Session as SessionRow
from adapter.events.consumer import EventConsumer
from adapter.runtime.client import RuntimeUnavailable
from application.artifact.use_case import RecordArtifact
from application.handoff.model import HandoffDraftUnavailable
from application.session.model import Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans_contracts import HandoffDraft, SSEEvent, SSEEventType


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


def create_session_row(
    user: UserRow,
    *,
    stage: str = "molecule",
    depth: int = 0,
    parent_session_id: UUID | None = None,
    handoff_id: UUID | None = None,
    status: str = "active",
    title: str = "高镍三元电解液添加剂筛查",
) -> Session:
    session = Session(
        id=uuid4(),
        tenant_id=user.tenant_id,
        user_id=user.id,
        stage=stage,
        title=title,
        status=status,
        depth=depth,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        parent_session_id=parent_session_id,
        handoff_id=handoff_id,
    )
    DjangoSessionRepository().add(session)
    return session


def seed_artifact(session: Session) -> UUID:
    artifact = RecordArtifact(DjangoArtifactRepository()).execute(
        tenant_id=session.tenant_id,
        session_id=session.id,
        artifact_id=uuid4(),
        artifact_type="molecule_candidates",
        title="候选分子（1 个）",
        summary="已排序",
        payload={"candidates": [{"molecule_id": "M-001", "name": "1,3-丙烷磺酸内酯"}]},
    )
    return artifact.id


def post_json(client: Client, url: str, payload: dict | None = None, **extra):
    return client.post(
        url,
        data=json.dumps(payload or {}),
        content_type="application/json",
        **extra,
    )


def draft_for(session: Session, artifacts: list[UUID], instruction: str = "") -> HandoffDraft:
    return HandoffDraft(
        from_stage=session.stage,
        to_stage="formulation" if session.stage == "molecule" else "material",
        instruction=instruction,
        prompt="基于上游候选分子筛选满足高镍三元电解液要求的配方。",
        payload={
            "candidates": [
                {
                    "molecule_id": "M-001",
                    "smiles": "O=S1(=O)CCCO1",
                    "name": "1,3-丙烷磺酸内酯",
                    "properties": {"homo_ev": -7.1},
                    "rank": 1,
                    "rationale": "成膜性能好",
                }
            ],
            "criteria": {"weights": {"homo_ev": -1.0}},
            "evidence_refs": ["P-1"],
        },
        artifact_refs=[str(ref) for ref in artifacts],
        suggested_skills=["formulation_screening"],
        redaction_notes=["凭据"],
    )


def create_draft_via_api(
    client: Client, session: Session, artifacts: list[UUID], instruction: str = "优先成膜"
) -> dict:
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.draft_handoff.return_value = draft_for(
            session, artifacts, instruction
        )
        response = post_json(
            client, f"/api/sessions/{session.id}/handoff/drafts", {"instruction": instruction}
        )
    assert response.status_code == 201, response.content
    return response.json()["handoff"]


@pytest.mark.django_db(databases=["default", "session"])
def test_handoff_draft_generates_draft_without_writing_messages() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    artifact_id = seed_artifact(session)
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.draft_handoff.return_value = draft_for(
            session, [artifact_id], "优先成膜"
        )
        response = post_json(
            client,
            f"/api/sessions/{session.id}/handoff/drafts",
            {"instruction": "优先成膜"},
        )
        assert response.status_code == 201
        request = gateway.return_value.draft_handoff.call_args.args[0]
        assert request.session_id == str(session.id)
        assert request.tenant_id == str(tenant.id)
        assert request.instruction == "优先成膜"

    handoff = response.json()["handoff"]
    assert handoff["status"] == "draft"
    assert handoff["from_stage"] == "molecule"
    assert handoff["to_stage"] == "formulation"
    assert handoff["instruction"] == "优先成膜"
    assert handoff["artifact_refs"] == [str(artifact_id)]
    assert handoff["suggested_skills"] == ["formulation_screening"]
    assert handoff["payload"]["candidates"][0]["molecule_id"] == "M-001"
    assert handoff["to_session_id"] is None

    assert MessageRow.objects.using("session").filter(session_id=session.id).count() == 0
    row = HandoffDocumentRow.objects.using("session").get(id=UUID(handoff["handoff_id"]))
    assert row.status == "draft"
    actions = list(
        AuditLogRow.objects.using("session")
        .filter(resource_id=row.id)
        .values_list("action", flat=True)
    )
    assert actions == ["handoff.draft_created"]
    detail = AuditLogRow.objects.using("session").get(resource_id=row.id).detail
    assert "candidates" not in json.dumps(detail)


@pytest.mark.django_db(databases=["default", "session"])
def test_handoff_draft_rejects_final_stage_max_depth_and_viewer() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    viewer = create_user("viewer", tenant)
    root = create_session_row(member, stage="molecule", depth=0)
    child = create_session_row(
        member, stage="formulation", depth=1, parent_session_id=root.id
    )
    material = create_session_row(
        member, stage="material", depth=2, parent_session_id=child.id
    )
    deep = create_session_row(
        member, stage="formulation", depth=3, parent_session_id=material.id
    )
    client = Client()
    login_client(client, member)

    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        material_response = post_json(
            client, f"/api/sessions/{material.id}/handoff/drafts", {}
        )
        deep_response = post_json(client, f"/api/sessions/{deep.id}/handoff/drafts", {})
        assert material_response.status_code == 409
        assert deep_response.status_code == 409
        assert gateway.return_value.draft_handoff.call_count == 0

    viewer_client = Client()
    login_client(viewer_client, viewer)
    session = create_session_row(viewer)
    viewer_response = post_json(
        viewer_client, f"/api/sessions/{session.id}/handoff/drafts", {}
    )
    assert viewer_response.status_code == 403


@pytest.mark.django_db(databases=["default", "session"])
def test_handoff_draft_maps_runtime_unavailable_and_conflict() -> None:

    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    client = Client()
    login_client(client, member)
    with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
        gateway.return_value.draft_handoff.side_effect = RuntimeUnavailable("down")
        down = post_json(client, f"/api/sessions/{session.id}/handoff/drafts", {})
        assert down.status_code == 502
        gateway.return_value.draft_handoff.side_effect = HandoffDraftUnavailable("empty")
        response = post_json(client, f"/api/sessions/{session.id}/handoff/drafts", {})
        assert response.status_code == 409
        assert response.json()["code"] == "CONFLICT"


@pytest.mark.django_db(databases=["default", "session"])
def test_confirm_writes_handoff_session_and_outbox_in_one_transaction_and_is_idempotent() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    artifact_id = seed_artifact(session)
    client = Client()
    login_client(client, member)
    draft = create_draft_via_api(client, session, [artifact_id])

    edited_payload = {
        "candidates": [
            {
                "molecule_id": "M-002",
                "smiles": "C1COC(=O)O1",
                "name": "碳酸乙烯酯",
                "properties": {"homo_ev": -8.0},
                "rank": 1,
                "rationale": "用户勾选保留",
            }
        ],
        "criteria": {"weights": {"homo_ev": -1.0}},
        "evidence_refs": ["P-1"],
    }
    confirm_url = f"/api/sessions/{session.id}/handoffs/{draft['handoff_id']}/confirm"
    response = post_json(
        client,
        confirm_url,
        {"prompt": "用户编辑后的任务说明", "payload": edited_payload},
        HTTP_IDEMPOTENCY_KEY="idem-1",
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["handoff"]["status"] == "confirmed"
    assert body["handoff"]["prompt"] == "用户编辑后的任务说明"
    assert body["handoff"]["payload"]["candidates"][0]["molecule_id"] == "M-002"
    downstream = body["session"]
    assert downstream["parent_session_id"] == str(session.id)
    assert downstream["handoff_id"] == draft["handoff_id"]
    assert downstream["depth"] == 1
    assert downstream["stage"] == "formulation"
    assert downstream["status"] == "initializing"

    outbox = OutboxEventRow.objects.using("session").filter(aggregate_id=UUID(draft["handoff_id"]))
    assert outbox.count() == 1
    event = outbox.get()
    assert event.status == "pending"
    assert event.event_type == "handoff.confirmed"
    assert event.payload["to_session_id"] == downstream["id"]
    assert event.payload["prompt"] == "用户编辑后的任务说明"
    assert event.payload["payload"]["candidates"][0]["molecule_id"] == "M-002"
    assert event.payload["suggested_skills"] == ["formulation_screening"]

    # Retrying with the same Idempotency-Key returns the same session and does not fork.
    retry = post_json(
        client,
        confirm_url,
        {"prompt": "不同的编辑"},
        HTTP_IDEMPOTENCY_KEY="idem-1",
    )
    assert retry.status_code == 200
    assert retry.json()["session"]["id"] == downstream["id"]
    assert retry.json()["handoff"]["prompt"] == "用户编辑后的任务说明"
    assert SessionRow.objects.using("session").filter(parent_session_id=session.id).count() == 1
    assert OutboxEventRow.objects.using("session").count() == 1

    # Confirmed documents are immutable even when re-confirmed with another key.
    immutable = post_json(
        client,
        confirm_url,
        {"prompt": "篡改"},
        HTTP_IDEMPOTENCY_KEY="idem-2",
    )
    assert immutable.status_code == 200
    assert immutable.json()["session"]["id"] == downstream["id"]
    row = HandoffDocumentRow.objects.using("session").get(id=UUID(draft["handoff_id"]))
    assert row.prompt == "用户编辑后的任务说明"
    assert row.idempotency_key == "idem-1"

    actions = list(
        AuditLogRow.objects.using("session")
        .filter(resource_id=row.id, action="handoff.confirmed")
        .values_list("action", flat=True)
    )
    assert len(actions) == 1


@pytest.mark.django_db(databases=["default", "session"])
def test_confirm_requires_idempotency_key_and_valid_draft() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    client = Client()
    login_client(client, member)
    draft = create_draft_via_api(client, session, [])
    url = f"/api/sessions/{session.id}/handoffs/{draft['handoff_id']}/confirm"

    missing = post_json(client, url, {})
    assert missing.status_code == 400
    assert missing.json()["code"] == "INVALID_INPUT"

    bad_payload = post_json(
        client,
        url,
        {"payload": {"candidates": "bad"}},
        HTTP_IDEMPOTENCY_KEY="idem-bad",
    )
    assert bad_payload.status_code == 400
    assert HandoffDocumentRow.objects.using("session").get(
        id=UUID(draft["handoff_id"])
    ).status == "draft"

    unknown = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{uuid4()}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="idem-unknown",
    )
    assert unknown.status_code == 404


@pytest.mark.django_db(databases=["default", "session"])
def test_confirm_failure_rolls_back_and_keeps_draft() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    client = Client()
    login_client(client, member)
    draft = create_draft_via_api(client, session, [])
    url = f"/api/sessions/{session.id}/handoffs/{draft['handoff_id']}/confirm"

    with patch(
        "adapter.db.handoff_repository.OutboxEventRow.objects.using"
    ) as using:
        using.return_value.create.side_effect = RuntimeError("outbox write failed")
        failed = post_json(client, url, {"prompt": "编辑"}, HTTP_IDEMPOTENCY_KEY="idem-fail")
        assert failed.status_code == 500

    row = HandoffDocumentRow.objects.using("session").get(id=UUID(draft["handoff_id"]))
    assert row.status == "draft"
    assert row.to_session_id is None
    assert row.idempotency_key is None
    assert SessionRow.objects.using("session").filter(parent_session_id=session.id).count() == 0
    assert OutboxEventRow.objects.using("session").count() == 0

    # The draft can still be confirmed after the failure.
    ok = post_json(client, url, {"prompt": "编辑"}, HTTP_IDEMPOTENCY_KEY="idem-ok")
    assert ok.status_code == 200
    assert ok.json()["handoff"]["status"] == "confirmed"


@pytest.mark.django_db(databases=["default", "session"])
def test_upstream_becomes_read_only_after_handoff_but_can_fork_again() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    artifact_id = seed_artifact(session)
    client = Client()
    login_client(client, member)
    draft = create_draft_via_api(client, session, [artifact_id])
    first = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{draft['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="fork-1",
    )
    assert first.status_code == 200
    first_child = first.json()["session"]

    detail = client.get(f"/api/sessions/{session.id}")
    assert detail.json()["session"]["read_only"] is True
    assert detail.json()["session"]["status"] == "active"

    blocked = post_json(client, f"/api/sessions/{session.id}/messages", {"content": "继续"})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "CONFLICT"
    artifact_blocked = client.patch(
        f"/api/sessions/{session.id}/artifacts/{artifact_id}",
        data=json.dumps({"action": "confirm"}),
        content_type="application/json",
    )
    assert artifact_blocked.status_code == 409
    assert MessageRow.objects.using("session").filter(session_id=session.id).count() == 0

    # A second handoff from the same session creates a fork.
    second_draft = create_draft_via_api(client, session, [artifact_id], "另一条路线")
    second = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{second_draft['handoff_id']}/confirm",
        {"prompt": "另一条路线的任务说明"},
        HTTP_IDEMPOTENCY_KEY="fork-2",
    )
    assert second.status_code == 200
    assert second.json()["session"]["id"] != first_child["id"]
    assert SessionRow.objects.using("session").filter(parent_session_id=session.id).count() == 2

    handoffs = client.get(f"/api/sessions/{session.id}/handoffs").json()
    assert len(handoffs["handoffs"]) == 2
    assert handoffs["incoming"] is None


@pytest.mark.django_db(databases=["default", "session"])
def test_downstream_context_only_exposes_handoff_and_referenced_artifacts() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    referenced = seed_artifact(session)
    unreferenced = seed_artifact(session)
    MessageRow.objects.using("session").create(
        tenant_id=tenant.id,
        session_id=session.id,
        seq=1,
        role="user",
        content=[{"type": "text", "text": "上游机密聊天记录"}],
        created_at=datetime.now(UTC),
    )
    client = Client()
    login_client(client, member)
    draft = create_draft_via_api(client, session, [referenced])
    confirmed = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{draft['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="ctx-1",
    )
    downstream_id = confirmed.json()["session"]["id"]

    context = client.get(f"/api/sessions/{downstream_id}/handoff-context")
    assert context.status_code == 200
    body = context.json()
    assert body["handoff"]["handoff_id"] == draft["handoff_id"]
    assert [a["id"] for a in body["artifacts"]] == [str(referenced)]

    listed = client.get(f"/api/sessions/{downstream_id}/referenced-artifacts/{referenced}")
    assert listed.status_code == 200
    assert listed.json()["artifact"]["id"] == str(referenced)
    hidden = client.get(f"/api/sessions/{downstream_id}/referenced-artifacts/{unreferenced}")
    assert hidden.status_code == 404

    # Downstream message list only contains its own messages, never upstream history.
    messages = client.get(f"/api/sessions/{downstream_id}/messages").json()["messages"]
    assert messages == []

    # The referenced artifact is read-only from the downstream session.
    SessionRow.objects.using("session").filter(id=downstream_id).update(status="active")
    patch_response = client.patch(
        f"/api/sessions/{downstream_id}/artifacts/{referenced}",
        data=json.dumps({"action": "confirm"}),
        content_type="application/json",
    )
    assert patch_response.status_code == 404


@pytest.mark.django_db(databases=["default", "session"])
def test_retry_initialization_reenqueues_outbox_without_losing_handoff() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    client = Client()
    login_client(client, member)
    draft = create_draft_via_api(client, session, [])
    confirmed = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{draft['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="retry-1",
    )
    downstream_id = confirmed.json()["session"]["id"]
    SessionRow.objects.using("session").filter(id=downstream_id).update(
        status="initializing_failed"
    )

    retry = client.post(f"/api/sessions/{downstream_id}/handoff/retry")
    assert retry.status_code == 202
    assert retry.json()["session"]["status"] == "initializing"
    assert OutboxEventRow.objects.using("session").count() == 2
    assert HandoffDocumentRow.objects.using("session").get(
        id=UUID(draft["handoff_id"])
    ).status == "confirmed"

    # Retrying an already active session is a no-op.
    SessionRow.objects.using("session").filter(id=downstream_id).update(status="active")
    noop = client.post(f"/api/sessions/{downstream_id}/handoff/retry")
    assert noop.status_code == 202
    assert noop.json()["session"]["status"] == "active"
    assert OutboxEventRow.objects.using("session").count() == 2

    # A session without an incoming handoff cannot be retried.
    orphan = create_session_row(member, status="initializing_failed")
    root_retry = client.post(f"/api/sessions/{orphan.id}/handoff/retry")
    assert root_retry.status_code == 404


@pytest.mark.django_db(databases=["default", "session"])
def test_lineage_api_returns_recursive_tree_with_forks_and_read_only() -> None:
    tenant = create_tenant()
    member = create_user("member", tenant)
    other = create_user("member", tenant)
    root = create_session_row(member, title="根会话")
    client = Client()
    login_client(client, member)
    draft = create_draft_via_api(client, root, [])
    first = post_json(
        client,
        f"/api/sessions/{root.id}/handoffs/{draft['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="lineage-1",
    ).json()["session"]
    second_draft = create_draft_via_api(client, root, [])
    second = post_json(
        client,
        f"/api/sessions/{root.id}/handoffs/{second_draft['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="lineage-2",
    ).json()["session"]
    SessionRow.objects.using("session").filter(id=second["id"]).update(status="archived")

    # Grandchild under first fork.
    first_session = DjangoSessionRepository().get(tenant.id, UUID(first["id"]))
    grandchild = create_session_row(
        member,
        stage="material",
        depth=2,
        parent_session_id=first_session.id,
        handoff_id=uuid4(),
        title="孙会话",
    )
    create_session_row(other, title="他人会话")

    response = client.get("/api/sessions/lineage")
    assert response.status_code == 200
    roots = response.json()["roots"]
    assert len(roots) == 1
    root_node = roots[0]
    assert root_node["id"] == str(root.id)
    assert root_node["read_only"] is True
    assert len(root_node["children"]) == 2
    children = {child["id"]: child for child in root_node["children"]}
    assert children[first["id"]]["children"][0]["id"] == str(grandchild.id)
    assert children[second["id"]]["status"] == "archived"
    assert children[first["id"]]["read_only"] is False


@pytest.mark.django_db(databases=["default", "session"])
def test_consumer_marks_initializing_failed_and_activates_on_first_status() -> None:

    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member, status="initializing")
    consumer = EventConsumer(group="test-group")

    def status_event(status: str) -> SSEEvent:
        return SSEEvent(
            id=str(uuid4()),
            type=SSEEventType.SESSION_STATUS,
            session_id=str(session.id),
            data={"tenant_id": str(tenant.id), "run_id": "run-1", "status": status},
            created_at=datetime.now(UTC),
        )

    consumer.handle_event(status_event("initializing_failed"))
    row = SessionRow.objects.using("session").get(id=session.id)
    assert row.status == "initializing_failed"

    SessionRow.objects.using("session").filter(id=session.id).update(status="initializing")
    consumer.handle_event(status_event("running"))
    row.refresh_from_db(using="session")
    assert row.status == "active"
    assert row.run_state == "running"

    consumer.handle_event(status_event("idle"))
    row.refresh_from_db(using="session")
    assert row.run_state == "idle"
    assert row.status == "active"


@pytest.mark.django_db(databases=["default", "session"])
def test_handoff_document_persists_schema_version() -> None:

    tenant = create_tenant()
    member = create_user("member", tenant)
    session = create_session_row(member)
    client = Client()
    login_client(client, member)

    handoff = create_draft_via_api(client, session, [], "交接说明")
    assert handoff["schema_version"] == "1"
    row = HandoffDocumentRow.objects.using("session").get(id=handoff["handoff_id"])
    assert row.schema_version == "1"

    confirmed = post_json(
        client,
        f"/api/sessions/{session.id}/handoffs/{handoff['handoff_id']}/confirm",
        {},
        HTTP_IDEMPOTENCY_KEY="schema-version-1",
    )
    assert confirmed.status_code == 200, confirmed.content
    assert confirmed.json()["handoff"]["schema_version"] == "1"
    row.refresh_from_db(using="session")
    assert row.schema_version == "1"


@pytest.mark.django_db(databases=["default", "session"])
def test_confirm_idempotency_key_is_scoped_to_from_session_not_whole_tenant() -> None:
    tenant = create_tenant()
    alice = create_user("member", tenant)
    bob = create_user("member", tenant)
    alice_session = create_session_row(alice)
    bob_session = create_session_row(bob)
    alice_client = Client()
    login_client(alice_client, alice)
    bob_client = Client()
    login_client(bob_client, bob)
    alice_draft = create_draft_via_api(alice_client, alice_session, [])
    bob_draft = create_draft_via_api(bob_client, bob_session, [])

    alice_confirm = post_json(
        alice_client,
        f"/api/sessions/{alice_session.id}/handoffs/{alice_draft['handoff_id']}/confirm",
        {"prompt": "alice 的任务说明"},
        HTTP_IDEMPOTENCY_KEY="shared-key",
    )
    assert alice_confirm.status_code == 200, alice_confirm.content
    alice_downstream_id = alice_confirm.json()["session"]["id"]

    bob_confirm = post_json(
        bob_client,
        f"/api/sessions/{bob_session.id}/handoffs/{bob_draft['handoff_id']}/confirm",
        {"prompt": "bob 的任务说明"},
        HTTP_IDEMPOTENCY_KEY="shared-key",
    )
    assert bob_confirm.status_code == 200, bob_confirm.content
    body = bob_confirm.json()
    assert body["handoff"]["handoff_id"] == bob_draft["handoff_id"]
    assert body["handoff"]["prompt"] == "bob 的任务说明"
    assert body["session"]["id"] != alice_downstream_id
    assert body["session"]["parent_session_id"] == str(bob_session.id)
    assert body["session"]["handoff_id"] == bob_draft["handoff_id"]

    # Same user retrying with the same key still gets their own idempotent result.
    bob_retry = post_json(
        bob_client,
        f"/api/sessions/{bob_session.id}/handoffs/{bob_draft['handoff_id']}/confirm",
        {"prompt": "bob 的篡改"},
        HTTP_IDEMPOTENCY_KEY="shared-key",
    )
    assert bob_retry.status_code == 200
    assert bob_retry.json()["session"]["id"] == body["session"]["id"]
    assert bob_retry.json()["handoff"]["prompt"] == "bob 的任务说明"
    assert (
        SessionRow.objects.using("session").filter(parent_session_id=bob_session.id).count() == 1
    )

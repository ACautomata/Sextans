from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import HandoffDocument as HandoffDocumentRow
from adapter.db.session.models import Message as MessageRow
from adapter.db.session.models import OutboxEvent as OutboxEventRow
from adapter.db.session.models import Session as SessionRow
from adapter.events.consumer import EventConsumer
from application.session.model import HistoricalSessionReadOnly, Session
from django.contrib.auth.hashers import make_password
from django.test import Client
from sextans.contracts import HandoffDraft, SSEEvent, SSEEventType
from testsupport.historical_stage_fixture import HistoricalStageFixture


class TestHandoffApi:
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
        # A domain Session with a stage represents a migrated historical row, not a new task.
        DjangoSessionRepository().add(session)
        return session

    def seed_artifact(self, session: Session) -> UUID:
        artifact = HistoricalStageFixture(session).artifact(
            session,
            artifact_type="molecule_candidates",
            title="候选分子（1 个）",
            summary="已排序",
            payload={"candidates": [{"molecule_id": "M-001", "name": "1,3-丙烷磺酸内酯"}]},
        )
        return artifact.id

    def post_json(self, client: Client, url: str, payload: dict | None = None, **extra):
        return client.post(
            url,
            data=json.dumps(payload or {}),
            content_type="application/json",
            **extra,
        )

    def draft_for(
        self, session: Session, artifacts: list[UUID], instruction: str = ""
    ) -> HandoffDraft:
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

    def historical_handoff(
        self,
        session: Session,
        artifacts: list[UUID],
        instruction: str = "优先成膜",
        downstream_status: str = "active",
    ) -> tuple[dict, Session]:
        document, downstream = HistoricalStageFixture(session).handoff(
            session,
            self.draft_for(session, artifacts, instruction),
            downstream_status=downstream_status,
        )
        return {
            "handoff_id": str(document.id),
            "status": document.status,
            "from_stage": document.from_stage,
            "to_stage": document.to_stage,
            "instruction": document.instruction,
            "artifact_refs": document.artifact_refs,
            "suggested_skills": document.suggested_skills,
            "payload": document.payload,
            "to_session_id": str(downstream.id),
            "prompt": document.prompt,
            "schema_version": document.schema_version,
        }, downstream

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_handoff_is_browsable_without_creating_messages_or_runtime_calls(
        self,
    ) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        artifact_id = self.seed_artifact(session)
        handoff, downstream = self.historical_handoff(session, [artifact_id])
        client = Client()
        self.login_client(client, member)

        listed = client.get(f"/api/sessions/{session.id}/handoffs")
        assert listed.status_code == 200
        stored = listed.json()["handoffs"][0]
        assert stored["status"] == "confirmed"
        assert stored["from_stage"] == "molecule"
        assert stored["to_stage"] == "formulation"
        assert stored["instruction"] == "优先成膜"
        assert stored["artifact_refs"] == [str(artifact_id)]
        assert stored["suggested_skills"] == ["formulation_screening"]
        assert stored["payload"]["candidates"][0]["molecule_id"] == "M-001"
        assert stored["to_session_id"] == str(downstream.id)
        assert MessageRow.objects.using("session").filter(session_id=session.id).count() == 0

        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            response = self.post_json(client, f"/api/sessions/{session.id}/handoff/drafts", {})
            assert response.status_code == 409
            assert "historical" in response.json()["message"]
            gateway.return_value.draft_handoff.assert_not_called()
        assert HandoffDocumentRow.objects.using("session").count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_handoff_draft_rejects_final_stage_max_depth_and_viewer(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        viewer = self.create_user("viewer", tenant)
        root = self.create_session_row(member, stage="molecule", depth=0)
        child = self.create_session_row(
            member, stage="formulation", depth=1, parent_session_id=root.id
        )
        material = self.create_session_row(
            member, stage="material", depth=2, parent_session_id=child.id
        )
        deep = self.create_session_row(
            member, stage="formulation", depth=3, parent_session_id=material.id
        )
        client = Client()
        self.login_client(client, member)

        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            material_response = self.post_json(
                client, f"/api/sessions/{material.id}/handoff/drafts", {}
            )
            deep_response = self.post_json(client, f"/api/sessions/{deep.id}/handoff/drafts", {})
            assert material_response.status_code == 409
            assert deep_response.status_code == 409
            assert gateway.return_value.draft_handoff.call_count == 0

        viewer_client = Client()
        self.login_client(viewer_client, viewer)
        session = self.create_session_row(viewer)
        viewer_response = self.post_json(
            viewer_client, f"/api/sessions/{session.id}/handoff/drafts", {}
        )
        assert viewer_response.status_code == 403

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_handoff_draft_returns_domain_conflict_before_runtime(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        client = Client()
        self.login_client(client, member)
        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            response = self.post_json(client, f"/api/sessions/{session.id}/handoff/drafts", {})
            assert response.status_code == 409
            assert response.json()["code"] == "CONFLICT"
            assert "historical" in response.json()["message"]
            gateway.return_value.draft_handoff.assert_not_called()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_confirmed_handoff_and_outbox_remain_immutable_on_write_retries(
        self,
    ) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        artifact_id = self.seed_artifact(session)
        handoff, downstream = self.historical_handoff(session, [artifact_id])
        client = Client()
        self.login_client(client, member)
        original = HandoffDocumentRow.objects.using("session").get(id=UUID(handoff["handoff_id"]))
        original_payload = json.loads(json.dumps(original.payload))
        original_prompt = original.prompt
        confirm_url = f"/api/sessions/{session.id}/handoffs/{handoff['handoff_id']}/confirm"

        for key in ("idem-1", "idem-2"):
            response = self.post_json(
                client,
                confirm_url,
                {"prompt": "篡改", "payload": {"candidates": []}},
                HTTP_IDEMPOTENCY_KEY=key,
            )
            assert response.status_code == 409
            assert "historical" in response.json()["message"]

        detail = client.get(f"/api/sessions/{downstream.id}")
        assert detail.status_code == 200
        body = detail.json()["session"]
        assert body["parent_session_id"] == str(session.id)
        assert body["handoff_id"] == handoff["handoff_id"]
        assert body["depth"] == 1
        assert body["stage"] == "formulation"
        assert body["read_only"] is True
        outbox = OutboxEventRow.objects.using("session").get(
            aggregate_id=UUID(handoff["handoff_id"])
        )
        assert outbox.event_type == "handoff.confirmed"
        assert outbox.payload["to_session_id"] == str(downstream.id)
        assert outbox.payload["suggested_skills"] == ["formulation_screening"]
        assert SessionRow.objects.using("session").filter(parent_session_id=session.id).count() == 1
        assert OutboxEventRow.objects.using("session").count() == 1
        original.refresh_from_db(using="session")
        assert original.prompt == original_prompt
        assert original.payload == original_payload
        assert original.status == "confirmed"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_handoff_write_validation_cannot_mutate_confirmed_document(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        handoff, _ = self.historical_handoff(session, [])
        client = Client()
        self.login_client(client, member)
        url = f"/api/sessions/{session.id}/handoffs/{handoff['handoff_id']}/confirm"

        for headers in ({}, {"HTTP_IDEMPOTENCY_KEY": "idem-bad"}):
            response = self.post_json(client, url, {"payload": {"candidates": "bad"}}, **headers)
            assert response.status_code in (400, 409)
        unknown = self.post_json(
            client,
            f"/api/sessions/{session.id}/handoffs/{uuid4()}/confirm",
            {},
            HTTP_IDEMPOTENCY_KEY="idem-unknown",
        )
        assert unknown.status_code == 409
        row = HandoffDocumentRow.objects.using("session").get(id=UUID(handoff["handoff_id"]))
        assert row.status == "confirmed"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_handoff_failed_write_keeps_document_and_outbox_unchanged(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        handoff, _ = self.historical_handoff(session, [])
        client = Client()
        self.login_client(client, member)
        with patch("adapter.db.handoff_repository.OutboxEventRow.objects.using") as using:
            failed = self.post_json(
                client,
                f"/api/sessions/{session.id}/handoffs/{handoff['handoff_id']}/confirm",
                {"prompt": "编辑"},
                HTTP_IDEMPOTENCY_KEY="idem-fail",
            )
            assert failed.status_code == 409
            using.assert_not_called()
        row = HandoffDocumentRow.objects.using("session").get(id=UUID(handoff["handoff_id"]))
        assert row.status == "confirmed"
        assert OutboxEventRow.objects.using("session").count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_upstream_and_forks_are_read_only_without_new_handoffs(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        artifact_id = self.seed_artifact(session)
        _, first_child = self.historical_handoff(session, [artifact_id])
        self.historical_handoff(session, [artifact_id], "另一条路线")
        client = Client()
        self.login_client(client, member)
        detail = client.get(f"/api/sessions/{session.id}")
        assert detail.json()["session"]["read_only"] is True
        assert detail.json()["session"]["kind"] == "legacy_stage"
        blocked = self.post_json(
            client, f"/api/sessions/{session.id}/messages", {"content": "继续"}
        )
        assert blocked.status_code == 409
        artifact_blocked = client.patch(
            f"/api/sessions/{session.id}/artifacts/{artifact_id}",
            data=json.dumps({"action": "confirm"}),
            content_type="application/json",
        )
        assert artifact_blocked.status_code == 409
        assert (
            self.post_json(client, f"/api/sessions/{session.id}/handoff/drafts", {}).status_code
            == 409
        )
        assert MessageRow.objects.using("session").filter(session_id=session.id).count() == 0
        assert SessionRow.objects.using("session").filter(parent_session_id=session.id).count() == 2
        handoffs = client.get(f"/api/sessions/{session.id}/handoffs").json()
        assert len(handoffs["handoffs"]) == 2
        assert handoffs["incoming"] is None
        assert client.get(f"/api/sessions/{first_child.id}").status_code == 200

    @pytest.mark.django_db(databases=["default", "session"])
    def test_downstream_context_only_exposes_handoff_and_referenced_artifacts(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member)
        referenced = self.seed_artifact(session)
        unreferenced = self.seed_artifact(session)
        MessageRow.objects.using("session").create(
            tenant_id=tenant.id,
            session_id=session.id,
            seq=1,
            role="user",
            content=[{"type": "text", "text": "上游机密聊天记录"}],
            created_at=datetime.now(UTC),
        )
        client = Client()
        self.login_client(client, member)
        draft, downstream = self.historical_handoff(session, [referenced])
        downstream_id = downstream.id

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
        assert patch_response.status_code == 409

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_initialization_retry_is_read_only_and_preserves_handoff(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        handoff, downstream = self.historical_handoff(
            session,
            [],
            downstream_status="initializing_failed",
        )
        client = Client()
        self.login_client(client, member)
        detail = client.get(f"/api/sessions/{downstream.id}")
        assert detail.status_code == 200
        assert detail.json()["session"]["status"] == "initializing_failed"
        retry = client.post(f"/api/sessions/{downstream.id}/handoff/retry")
        assert retry.status_code == 409
        assert "historical" in retry.json()["message"]
        assert OutboxEventRow.objects.using("session").count() == 1
        row = HandoffDocumentRow.objects.using("session").get(id=UUID(handoff["handoff_id"]))
        assert row.status == "confirmed"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_lineage_api_returns_recursive_tree_with_forks_and_read_only(self) -> None:
        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        other = self.create_user("member", tenant)
        root = self.create_session_row(member, title="根会话")
        client = Client()
        self.login_client(client, member)
        _, first_child = self.historical_handoff(root, [])
        _, second_child = self.historical_handoff(root, [])
        first, second = str(first_child.id), str(second_child.id)
        SessionRow.objects.using("session").filter(id=second).update(status="archived")

        # Grandchild under first fork.
        first_session = DjangoSessionRepository().get(tenant.id, UUID(first))
        grandchild = self.create_session_row(
            member,
            stage="material",
            depth=2,
            parent_session_id=first_session.id,
            handoff_id=uuid4(),
            title="孙会话",
        )
        self.create_session_row(other, title="他人会话")

        response = client.get("/api/sessions/lineage")
        assert response.status_code == 200
        roots = response.json()["roots"]
        assert len(roots) == 1
        root_node = roots[0]
        assert root_node["id"] == str(root.id)
        assert root_node["read_only"] is True
        assert len(root_node["children"]) == 2
        children = {child["id"]: child for child in root_node["children"]}
        assert children[first]["children"][0]["id"] == str(grandchild.id)
        assert children[second]["status"] == "archived"
        assert children[first]["read_only"] is True

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_runtime_status_cannot_change_initialization_state(self) -> None:

        tenant = self.create_tenant()
        member = self.create_user("member", tenant)
        session = self.create_session_row(member, status="initializing")
        consumer = EventConsumer(group="test-group")
        for status in ("initializing_failed", "running", "idle"):
            with pytest.raises(HistoricalSessionReadOnly):
                consumer.handle_event(
                    SSEEvent(
                        id=str(uuid4()),
                        type=SSEEventType.SESSION_STATUS,
                        session_id=str(session.id),
                        data={"tenant_id": str(tenant.id), "run_id": "run-1", "status": status},
                        created_at=datetime.now(UTC),
                    )
                )
            row = SessionRow.objects.using("session").get(id=session.id)
            assert row.status == "initializing"
            assert row.run_state == "idle"
            assert row.active_run_id is None

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_handoff_document_retains_schema_version(self) -> None:
        member = self.create_user("member", self.create_tenant())
        session = self.create_session_row(member)
        handoff, downstream = self.historical_handoff(session, [], "交接说明")
        client = Client()
        self.login_client(client, member)
        listed = client.get(f"/api/sessions/{downstream.id}/handoffs")
        assert listed.status_code == 200
        assert listed.json()["incoming"]["schema_version"] == "1"
        row = HandoffDocumentRow.objects.using("session").get(id=UUID(handoff["handoff_id"]))
        assert row.schema_version == "1"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_historical_idempotency_keys_remain_scoped_to_their_original_upstream(self) -> None:
        tenant = self.create_tenant()
        alice = self.create_user("member", tenant)
        bob = self.create_user("member", tenant)
        alice_session = self.create_session_row(alice)
        bob_session = self.create_session_row(bob)
        alice_handoff, alice_downstream = self.historical_handoff(alice_session, [])
        bob_handoff, bob_downstream = self.historical_handoff(bob_session, [])
        assert alice_downstream.id != bob_downstream.id
        alice_row = HandoffDocumentRow.objects.using("session").get(
            id=UUID(alice_handoff["handoff_id"])
        )
        bob_row = HandoffDocumentRow.objects.using("session").get(
            id=UUID(bob_handoff["handoff_id"])
        )
        assert alice_row.from_session_id == alice_session.id
        assert bob_row.from_session_id == bob_session.id
        assert alice_row.to_session_id == alice_downstream.id
        assert bob_row.to_session_id == bob_downstream.id

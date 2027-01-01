from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Session as SessionRow
from application.artifact.use_case import RecordArtifact
from application.session.model import Session
from django.test import Client
from testsupport.rbac_fixtures import tenants, users


class TestResearchTaskApi:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_user_creates_a_stage_free_research_task_and_continues_its_main_conversation(
        self,
    ) -> None:
        member = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, member)

        created = client.post(
            "/api/sessions",
            data=json.dumps({"title": "低阻抗电解液研发"}),
            content_type="application/json",
        )

        assert created.status_code == 201, created.content
        session = created.json()["session"]
        assert session["kind"] == "research_task"
        assert "stage" not in session
        assert "handoff_id" not in session
        assert session["read_only"] is False
        assert session["history_completeness"] == "not_declared"

        with patch("adapter.web.views.HttpAgentRuntimeGateway") as gateway:
            gateway.return_value.start_run.return_value = "run-formulation-first"
            first = client.post(
                f"/api/sessions/{session['id']}/messages",
                data=json.dumps({"content": "先校验这个配方，再检索替代分子"}),
                content_type="application/json",
            )
            assert first.status_code == 202, first.content
            request = gateway.return_value.start_run.call_args.args[0]
            assert request.session_kind == "research_task"
            assert "stage" not in request.model_dump(mode="json")

            released = DjangoSessionRepository().release_run(
                member.tenant_id, UUID(session["id"]), datetime.now(UTC), run_id=request.run_id
            )
            assert released is not None
            second = client.post(
                f"/api/sessions/{session['id']}/messages",
                data=json.dumps({"content": "新增沸点约束，修订上一步计划"}),
                content_type="application/json",
            )
            assert second.status_code == 202, second.content
            assert gateway.return_value.start_run.call_count == 2

        row = SessionRow.objects.using("session").get(id=session["id"])
        assert row.kind == "research_task"
        messages = client.get(f"/api/sessions/{session['id']}/messages")
        assert messages.status_code == 200
        assert [message["seq"] for message in messages.json()["messages"]] == [1, 2]
        assert client.get(f"/api/sessions/{session['id']}/goals").json()["goals"] == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_handoff_routes_are_removed(self) -> None:
        member = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, member)
        created = client.post(
            "/api/sessions",
            data=json.dumps({"title": "统一研发任务"}),
            content_type="application/json",
        )
        session_id = created.json()["session"]["id"]
        handoff_id = uuid4()
        for method, path in (
            ("post", f"/api/sessions/{session_id}/handoff/drafts"),
            ("post", f"/api/sessions/{session_id}/handoff/retry"),
            ("get", f"/api/sessions/{session_id}/handoffs"),
            ("post", f"/api/sessions/{session_id}/handoffs/{handoff_id}/confirm"),
            ("get", f"/api/sessions/{session_id}/handoff-context"),
            ("get", f"/api/sessions/{session_id}/referenced-artifacts/{uuid4()}"),
        ):
            response = getattr(client, method)(
                path,
                data=json.dumps({}) if method == "post" else None,
                content_type="application/json",
            )
            assert response.status_code == 404, (path, response.content)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_research_task_revision_preserves_the_superseded_artifact_and_its_provenance(
        self,
    ) -> None:
        member = users.create(tenant=tenants.create())
        task = Session.create(
            tenant_id=member.tenant_id, user_id=member.id, now=datetime.now(UTC), title="研发任务"
        )
        DjangoSessionRepository().add(task)
        artifacts = DjangoArtifactRepository()
        original = RecordArtifact(artifacts).execute(
            tenant_id=task.tenant_id,
            session_id=task.id,
            artifact_id=uuid4(),
            artifact_type="formulation_candidates",
            title="配方 v1",
            summary="原始校验",
            payload={"candidates": [{"formula_id": "F1"}]},
        )
        revised = RecordArtifact(artifacts).execute(
            tenant_id=task.tenant_id,
            session_id=task.id,
            artifact_id=uuid4(),
            artifact_type="formulation_candidates",
            title="配方 v2",
            summary="增加闪点约束后修订",
            payload={"candidates": [{"formula_id": "F2"}]},
            refs=[str(original.id)],
            supersedes_artifact_id=original.id,
        )

        assert original.revision == 1
        assert revised.revision == 2
        assert revised.supersedes_artifact_id == original.id
        assert revised.refs == [str(original.id)]
        assert artifacts.get(task.tenant_id, task.id, original.id).payload == {
            "candidates": [{"formula_id": "F1"}]
        }
        assert artifacts.get(task.tenant_id, task.id, original.id).summary == "原始校验"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_lineage_api_returns_recursive_tree_with_forks(self) -> None:
        tenant = tenants.create()
        member = users.create(tenant=tenant)
        other = users.create(tenant=tenant)
        repo = DjangoSessionRepository()
        now = datetime.now(UTC)
        root = Session.create(
            tenant_id=member.tenant_id, user_id=member.id, now=now, title="根任务"
        )
        repo.add(root)

        def child(parent: Session, depth: int, title: str, status: str = "active") -> Session:
            session = Session(
                id=uuid4(),
                tenant_id=member.tenant_id,
                user_id=member.id,
                title=title,
                status=status,
                depth=depth,
                parent_session_id=parent.id,
                created_at=now,
                updated_at=now,
                kind="research_task",
            )
            repo.add(session)
            return session

        first = child(root, 1, "第一分支")
        second = child(root, 1, "第二分支", status="archived")
        grandchild = child(first, 2, "孙任务")
        repo.add(
            Session.create(tenant_id=other.tenant_id, user_id=other.id, now=now, title="他人任务")
        )

        client = Client()
        users.login(client, member)
        response = client.get("/api/sessions/lineage")
        assert response.status_code == 200
        roots = response.json()["roots"]
        assert len(roots) == 1
        root_node = roots[0]
        assert root_node["id"] == str(root.id)
        assert root_node["kind"] == "research_task"
        assert root_node["read_only"] is False
        assert "stage" not in root_node
        children = {node["id"]: node for node in root_node["children"]}
        assert set(children) == {str(first.id), str(second.id)}
        assert children[str(first.id)]["children"][0]["id"] == str(grandchild.id)
        assert children[str(second.id)]["status"] == "archived"

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from application.artifact.use_case import RecordArtifact
from application.session.model import HistoricalSessionReadOnly, Session, SessionBusy
from django.test import Client
from sextans.contracts import SSEEvent, SSEEventType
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
        assert session["stage"] is None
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
            assert request.stage is None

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
        assert row.stage is None
        messages = client.get(f"/api/sessions/{session['id']}/messages")
        assert messages.status_code == 200
        assert [message["seq"] for message in messages.json()["messages"]] == [1, 2]
        assert client.get(f"/api/sessions/{session['id']}/goals").json()["goals"] == []

    @pytest.mark.django_db(databases=["default", "session"])
    def test_legacy_stage_sessions_are_browsable_but_all_writes_and_new_handoffs_are_rejected(
        self,
    ) -> None:
        member = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, member)
        session = Session(
            id=uuid4(),
            tenant_id=member.tenant_id,
            user_id=member.id,
            stage="molecule",
            title="历史分子筛查",
            status="active",
            depth=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        repo = DjangoSessionRepository()
        repo.add(session)
        with pytest.raises(SessionBusy):
            repo.claim_run(member.tenant_id, session.id, datetime.now(UTC), run_id="forbidden")

        detail = client.get(f"/api/sessions/{session.id}")
        assert detail.status_code == 200
        assert detail.json()["session"]["kind"] == "legacy_stage"
        assert detail.json()["session"]["stage"] == "molecule"
        assert detail.json()["session"]["read_only"] is True
        assert detail.json()["session"]["history_completeness"] == "not_declared"

        for method, path, payload in (
            (
                "post",
                f"/api/sessions/{session.id}/goals",
                {"objective": "检索", "request_id": str(uuid4())},
            ),
            ("post", f"/api/sessions/{session.id}/goals/{uuid4()}/cancel", None),
            ("post", f"/api/sessions/{session.id}/messages", {"content": "继续对话"}),
            ("post", f"/api/sessions/{session.id}/handoff/drafts", {"instruction": "新交接"}),
            ("post", f"/api/sessions/{session.id}/archive", None),
            ("post", f"/api/sessions/{session.id}/stop", None),
        ):
            response = getattr(client, method)(
                path,
                data=json.dumps(payload) if payload is not None else None,
                content_type="application/json" if payload is not None else "",
            )
            assert response.status_code == 409, response.content
            assert response.json()["code"] == "CONFLICT"
            assert "historical" in response.json()["message"]

        assert SessionRow.objects.using("session").count() == 1
        assert client.get(f"/api/sessions/{session.id}/messages").status_code == 200
        assert client.get(f"/api/sessions/{session.id}/artifacts").status_code == 200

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
    def test_legacy_stage_creation_and_research_task_handoff_confirmation_are_rejected(
        self,
    ) -> None:
        member = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, member)

        legacy = client.post(
            "/api/sessions",
            data=json.dumps({"stage": "molecule", "title": "不应创建的历史会话"}),
            content_type="application/json",
        )
        assert legacy.status_code == 400, legacy.content
        assert legacy.json()["code"] == "INVALID_INPUT"
        assert "no longer" in legacy.json()["message"]
        assert SessionRow.objects.using("session").count() == 0

        created = client.post(
            "/api/sessions",
            data=json.dumps({"title": "统一研发任务"}),
            content_type="application/json",
        )
        task_id = created.json()["session"]["id"]
        draft = client.post(
            f"/api/sessions/{task_id}/handoff/drafts",
            data=json.dumps({"instruction": "进入配方阶段"}),
            content_type="application/json",
        )
        assert draft.status_code == 409
        assert "not available" in draft.json()["message"]
        confirmed = client.post(
            f"/api/sessions/{task_id}/handoffs/{uuid4()}/confirm",
            data=json.dumps({}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="new-handoff",
        )
        assert confirmed.status_code == 409, confirmed.content
        assert "not available" in confirmed.json()["message"]
        assert SessionRow.objects.using("session").count() == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_late_artifact_event_cannot_write_to_a_legacy_stage_session(self) -> None:
        member = users.create(tenant=tenants.create())
        session = Session(
            id=uuid4(),
            tenant_id=member.tenant_id,
            user_id=member.id,
            stage="molecule",
            title="历史分子筛查",
            status="active",
            depth=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        event = SSEEvent(
            id="legacy-artifact-event",
            type=SSEEventType.ARTIFACT_CREATED,
            session_id=str(session.id),
            data={
                "schema_version": "1",
                "tenant_id": str(member.tenant_id),
                "artifact_id": str(uuid4()),
                "artifact_type": "molecule_candidates",
                "title": "迟到产物",
                "summary": "不应写入",
                "payload": {"candidates": []},
                "refs": [],
                "tool_call_id": "late-call",
            },
            created_at=datetime.now(UTC),
        )

        with pytest.raises(HistoricalSessionReadOnly):
            EventConsumer(group="research-task-test").handle_event(event)
        assert ArtifactRow.objects.using("session").count() == 0

    @pytest.mark.django_db(databases=["default", "session"])
    def test_late_runtime_events_cannot_mutate_a_legacy_stage_session(self) -> None:
        member = users.create(tenant=tenants.create())
        session = Session(
            id=uuid4(),
            tenant_id=member.tenant_id,
            user_id=member.id,
            stage="molecule",
            title="保留的历史运行状态",
            status="initializing",
            run_state="running",
            active_run_id="historical-run",
            depth=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        consumer = EventConsumer(group="research-task-test")

        for index, (event_type, data) in enumerate(
            (
                (
                    SSEEventType.TOOL_CALL_STARTED,
                    {
                        "tenant_id": str(member.tenant_id),
                        "tool_call_id": "late-call",
                        "tool_name": "search_compounds",
                        "mcp_server": "compound",
                        "input": {},
                        "review_result": "allow",
                    },
                ),
                (
                    SSEEventType.SESSION_STATUS,
                    {
                        "tenant_id": str(member.tenant_id),
                        "status": "idle",
                        "run_id": "historical-run",
                    },
                ),
            )
        ):
            event = SSEEvent(
                id=f"legacy-runtime-event-{index}",
                type=event_type,
                session_id=str(session.id),
                data=data,
                created_at=datetime.now(UTC),
            )
            with pytest.raises(HistoricalSessionReadOnly):
                consumer.handle_event(event)

        unchanged = SessionRow.objects.using("session").get(id=session.id)
        assert unchanged.status == "initializing"
        assert unchanged.run_state == "running"
        assert unchanged.active_run_id == "historical-run"
        assert ToolCallRow.objects.using("session").count() == 0

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
from adapter.db.archive.models import RawArchiveRecord
from adapter.db.archive.repository import DjangoRawArchiveRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import AuditLog, Message
from adapter.storage.archive import InMemoryRawObjectStore
from application.archive.exceptions import RawArchiveUnavailable
from application.archive.model import RawArchiveDraft
from django.core.management import call_command
from django.db import connections, transaction
from django.test import Client
from sextans.common import InternalToken
from test_rbac_api import create_session_row, create_tenant, create_user, login_client


class TestRawArchiveApi:
    @pytest.fixture(autouse=True)
    def archive_store(self, settings):

        store = InMemoryRawObjectStore()
        settings.RAW_ARCHIVE_STORE = store
        return store

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_control_plane_append_removes_staging_after_completion(self, archive_store) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        record = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=member.id,
                session_id=session.id,
                run_id="run-staging-cleanup",
                actor_kind="main_assistant",
                role="member",
                kind="collaboration.message",
                payload={"message": "完成归档后清理暂存副本"},
                now=datetime.now(UTC),
            )
        )

        assert all(not key.startswith("raw-staging/") for key in archive_store.objects)
        assert len(archive_store.objects) == 1
        assert f"raw/{tenant.id}/{session.id}/{record.id}/" in next(iter(archive_store.objects))

        with pytest.raises(RawArchiveUnavailable):
            archive_store.discard_staging("raw/protected/final.json")
        assert len(archive_store.objects) == 1

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_public_archive_read_returns_complete_raw_bytes_hash_and_history_source(self) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        raw = {"tool": "search_compounds", "result": "未截断的完整结果" * 2000}
        record = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=member.id,
                session_id=session.id,
                run_id="run-public-read",
                actor_kind="main_assistant",
                role="member",
                kind="tool.result",
                payload=raw,
                now=datetime.now(UTC),
            )
        )
        client = Client()
        login_client(client, member)

        response = client.get(f"/api/sessions/{session.id}/raw-records/{record.id}")

        assert response.status_code == 200
        body = response.json()["record"]
        assert body["payload"] == raw
        assert (
            body["payload_text"]
            == '{"result":"' + ("未截断的完整结果" * 2000) + '","tool":"search_compounds"}'
        )
        assert body["sha256"] == hashlib.sha256(body["payload_text"].encode()).hexdigest()
        assert body["integrity"] == "complete"
        assert body["source"] == "raw_runtime"
        assert body["sequence"] == 1
        assert (
            client.get(f"/api/sessions/{session.id}/raw-records/{record.id}/raw").content
            == body["payload_text"].encode()
        )
        listed = client.get(f"/api/sessions/{session.id}/raw-records")
        assert listed.json()["status"]["archive"] == "complete"
        assert [item["id"] for item in listed.json()["records"]] == [str(record.id)]

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_archive_read_uses_session_roles_tenant_and_task_scope(self) -> None:

        tenant = create_tenant()
        owner = create_user("member", tenant)
        other = create_user("member", tenant)
        admin = create_user("admin", tenant)
        viewer = create_user("viewer", tenant)
        outsider = create_user("admin")
        session = create_session_row(owner)
        other_session = create_session_row(other)
        record = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=owner.id,
                session_id=session.id,
                run_id="run-rbac",
                actor_kind="main_assistant",
                role="member",
                kind="model.response",
                payload={"content": "租户内受限内容"},
                now=datetime.now(UTC),
            )
        )

        for user in (owner, admin, viewer):
            client = Client()
            login_client(client, user)
            assert (
                client.get(f"/api/sessions/{session.id}/raw-records/{record.id}").status_code == 200
            )

        client = Client()
        login_client(client, other)
        assert client.get(f"/api/sessions/{session.id}/raw-records").status_code == 403
        assert (
            client.get(f"/api/sessions/{other_session.id}/raw-records/{record.id}").status_code
            == 404
        )

        login_client(client, outsider)
        assert client.get(f"/api/sessions/{session.id}/raw-records").status_code == 404

        login_client(client, owner)
        for method in ("put", "patch", "delete"):
            response = getattr(client, method)(
                f"/api/sessions/{session.id}/raw-records/{record.id}",
                data='{"payload": {}}',
                content_type="application/json",
            )
            assert response.status_code == 405

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_staged_object_is_not_retrievable_until_metadata_commits_completion(
        self, archive_store
    ) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        repository = DjangoRawArchiveRepository()
        draft = RawArchiveDraft.create(
            tenant_id=tenant.id,
            user_id=member.id,
            session_id=session.id,
            run_id="run-staging",
            actor_kind="main_assistant",
            role="member",
            kind="tool.result",
            payload={"report": "完整报告" * 3000},
            now=datetime.now(UTC),
        )

        with (
            patch(
                "django.db.models.query.QuerySet.create",
                side_effect=ConnectionError("metadata database interrupted"),
            ),
            pytest.raises(RawArchiveUnavailable),
        ):
            repository.append(draft)

        anomalies = repository.reconcile(tenant.id, session.id)
        assert len(anomalies) == 1
        assert anomalies[0].kind == "orphaned_staging_object"
        assert repository.list_for_session(tenant.id, session.id) == []
        assert repository.status(tenant.id, session.id).raw_missing is True

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_object_and_metadata_failures_are_visible_and_fail_closed(self, archive_store) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        repository = DjangoRawArchiveRepository()
        draft = RawArchiveDraft.create(
            tenant_id=tenant.id,
            user_id=member.id,
            session_id=session.id,
            run_id="run-object-outage",
            actor_kind="main_assistant",
            role="member",
            kind="tool.result",
            payload={"report": "完整结果"},
            now=datetime.now(UTC),
        )
        archive_store.fail_put = True
        with pytest.raises(RawArchiveUnavailable):
            repository.append(draft)
        assert repository.list_for_session(tenant.id, session.id) == []
        archive_store.fail_put = False
        record = repository.append(draft)
        archive_store.objects[
            next(key for key in archive_store.objects if key.startswith("raw/"))
        ] = b"corrupted"
        client = Client()
        login_client(client, member)
        response = client.get(f"/api/sessions/{session.id}/raw-records/{record.id}")
        assert response.status_code == 409
        assert response.json()["code"] == "DATA_MISSING"
        assert any(
            item.kind == "hash_mismatch" for item in repository.reconcile(tenant.id, session.id)
        )

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_object_outage_is_unavailable_and_historical_source_stays_limited(
        self, archive_store
    ) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        repository = DjangoRawArchiveRepository()
        record = repository.append(
            RawArchiveDraft.historical(
                tenant_id=tenant.id,
                user_id=member.id,
                session_id=session.id,
                run_id="run-historical",
                kind="historical.message",
                payload={"content": "只能证明现存 checkpoint 字节"},
                now=datetime.now(UTC),
            )
        )
        client = Client()
        login_client(client, member)
        detail = f"/api/sessions/{session.id}/raw-records/{record.id}"

        response = client.get(detail)
        assert response.status_code == 200
        assert response.json()["record"]["source"] == "historical_checkpoint"
        assert response.json()["record"]["integrity"] == "limited"
        assert response.json()["record"]["history_completeness"] == "limited"

        archive_store.fail_get = True
        response = client.get(detail)
        assert response.status_code == 503
        assert response.json()["code"] == "UPSTREAM_UNAVAILABLE"

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_completion_outage_is_not_readable_and_reconciliation_exposes_pending_metadata(
        self,
    ) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        repository = DjangoRawArchiveRepository()
        draft = RawArchiveDraft.create(
            tenant_id=tenant.id,
            user_id=member.id,
            session_id=session.id,
            run_id="run-completion-outage",
            actor_kind="main_assistant",
            role="member",
            kind="tool.result",
            payload={"report": "完整结果"},
            now=datetime.now(UTC),
        )

        real_execute = connections["session"].cursor

        def completion_outage(*args, **kwargs):
            cursor = real_execute(*args, **kwargs)
            original_execute = cursor.execute

            def execute(sql, params=None):
                if "complete_raw_archive_record" in sql:
                    raise ConnectionError("archive metadata completion interrupted")
                return original_execute(sql, params)

            cursor.execute = execute
            return cursor

        with (
            patch.object(connections["session"], "cursor", completion_outage),
            pytest.raises(RawArchiveUnavailable),
        ):
            repository.append(draft)

        row = RawArchiveRecord.objects.using("session").get(session_id=session.id)
        assert row.complete is False
        assert row.completed_at is None
        assert repository.list_for_session(tenant.id, session.id) == []
        anomalies = repository.reconcile(tenant.id, session.id)
        assert any(
            item.kind == "incomplete_metadata" and item.record_id == row.id for item in anomalies
        )

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_message_deletion_and_audit_purge_do_not_touch_raw_archive(self, archive_store) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        now = datetime.now(UTC)
        message = Message.objects.using("session").create(
            tenant_id=tenant.id,
            session_id=session.id,
            seq=1,
            role="user",
            content=[{"type": "text", "text": "普通消息可回滚"}],
            created_at=now,
        )
        AuditLog.objects.using("session").create(
            tenant_id=tenant.id,
            actor_id=member.id,
            action="test.old",
            outcome="success",
            created_at=now.replace(year=now.year - 2),
        )
        record = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=member.id,
                session_id=session.id,
                run_id="run-retention",
                actor_kind="main_assistant",
                role="member",
                kind="user.input",
                payload={"message_id": str(message.id), "content": "永久原始字节"},
                now=now,
            )
        )

        DjangoSessionRepository().delete_message(tenant.id, session.id, message.id)
        call_command("purge_audit_logs", days=180)

        assert not Message.objects.using("session").filter(id=message.id).exists()
        assert not AuditLog.objects.using("session").filter(action="test.old").exists()
        assert RawArchiveRecord.objects.using("session").filter(id=record.id).exists()
        client = Client()
        login_client(client, member)
        response = client.get(f"/api/sessions/{session.id}/raw-records/{record.id}/raw")
        assert response.status_code == 200
        assert response.content == record.payload_text.encode("utf-8")

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_database_append_only_guards_reject_mutation_and_recompletion(self) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        record = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=member.id,
                session_id=session.id,
                run_id="run-append-only",
                actor_kind="main_assistant",
                role="member",
                kind="tool.result",
                payload={"result": "不可变"},
                now=datetime.now(UTC),
            )
        )

        with connections["session"].cursor() as cursor:
            for statement, parameters in (
                (
                    "UPDATE raw_archive_record SET payload_text = 'forged' WHERE id = %s",
                    [record.id],
                ),
                ("UPDATE raw_archive_record SET completed_at = NULL WHERE id = %s", [record.id]),
                ("DELETE FROM raw_archive_record WHERE id = %s", [record.id]),
            ):
                with transaction.atomic(using="session"), pytest.raises(Exception) as failure:
                    cursor.execute(statement, parameters)
                assert "archive" in str(failure.value)
            cursor.execute("SELECT complete_raw_archive_record(%s)", [record.id])
            assert cursor.fetchone() == (None,)

        assert DjangoRawArchiveRepository().get(tenant.id, session.id, record.id) == record

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_internal_memory_raw_read_preserves_verbatim_content_and_real_user_scope(
        self,
        settings,
    ) -> None:

        tenant = create_tenant()
        owner = create_user("member", tenant)
        outsider = create_user("member")
        session = create_session_row(owner)
        payload = {"result": "核验报告" + "X" * 12050, "passed": True}
        record = DjangoRawArchiveRepository().append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=owner.id,
                session_id=session.id,
                run_id="run-memory",
                actor_kind="main_assistant",
                role="member",
                kind="domain.validation.completed",
                payload=payload,
                now=datetime.now(UTC),
            )
        )
        settings.INTERNAL_JWT_SECRET = "memory-control-plane-test-secret-0123456789"

        def token(*, user=owner, task=session.id, scope="raw_archive:read"):
            return InternalToken.issue(
                secret=settings.INTERNAL_JWT_SECRET,
                tenant_id=str(user.tenant_id),
                user_id=str(user.id),
                session_id=str(task),
                request_id="raw-memory-test",
                scope=scope,
                role=user.role,
                actor_kind="main_assistant",
                actor_id="main",
            )

        path = f"/internal/research-tasks/{session.id}/raw-records/{record.id}"
        client = Client()
        assert client.get(path).status_code == 401
        assert (
            client.get(path, HTTP_AUTHORIZATION=f"Bearer {token(user=outsider)}").status_code == 404
        )
        assert (
            client.get(path, HTTP_AUTHORIZATION=f"Bearer {token(task=uuid4())}").status_code == 403
        )
        assert (
            client.get(path, HTTP_AUTHORIZATION=f"Bearer {token(scope='mcp:memory')}").status_code
            == 401
        )
        response = client.get(path, HTTP_AUTHORIZATION=f"Bearer {token()}")
        assert response.status_code == 200
        body = response.json()
        assert body["content"] == record.payload_text
        assert body["sha256"] == hashlib.sha256(body["content"].encode()).hexdigest()
        assert body["sequence"] == record.sequence
        assert body["integrity"] == "complete"
        assert body["provenance"] == "raw_fact"

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_internal_memory_raw_read_binds_teammate_actor_not_only_owner_user(
        self, settings
    ) -> None:

        tenant = create_tenant()
        owner = create_user("member", tenant)
        session = create_session_row(owner)
        teammate_id = uuid4()
        actor_id = f"teammate:{teammate_id}"
        payload = {"discussion": "协作者完整讨论" * 1500}
        repository = DjangoRawArchiveRepository()
        own_record = repository.append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=owner.id,
                session_id=session.id,
                run_id="run-teammate-memory",
                actor_kind="teammate",
                actor_id=actor_id,
                role="member",
                kind="collaboration.message",
                payload=payload,
                now=datetime.now(UTC),
            )
        )
        main_record = repository.append(
            RawArchiveDraft.create(
                tenant_id=tenant.id,
                user_id=owner.id,
                session_id=session.id,
                run_id="run-main-memory",
                actor_kind="main_assistant",
                actor_id="main",
                role="member",
                kind="tool.result",
                payload={"result": "主助手私有原始结果"},
                now=datetime.now(UTC),
            )
        )
        settings.INTERNAL_JWT_SECRET = "memory-control-plane-test-secret-0123456789"

        def token(*, kind="teammate", actor=actor_id):
            return InternalToken.issue(
                secret=settings.INTERNAL_JWT_SECRET,
                tenant_id=str(tenant.id),
                user_id=str(owner.id),
                session_id=str(session.id),
                request_id="raw-teammate-test",
                scope="raw_archive:read",
                role=owner.role,
                actor_kind=kind,
                actor_id=actor,
                teammate_id=str(teammate_id),
            )

        client = Client()
        own_path = f"/internal/research-tasks/{session.id}/raw-records/{own_record.id}"
        response = client.get(own_path, HTTP_AUTHORIZATION=f"Bearer {token()}")
        assert response.status_code == 200
        assert response.json()["content"] == own_record.payload_text
        assert response.json()["sequence"] == own_record.sequence
        assert response.json()["sha256"] == own_record.sha256
        main_token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(tenant.id),
            user_id=str(owner.id),
            session_id=str(session.id),
            request_id="raw-main-test",
            scope="raw_archive:read",
            role=owner.role,
            actor_kind="main_assistant",
            actor_id="main",
        )
        main_response = client.get(own_path, HTTP_AUTHORIZATION=f"Bearer {main_token}")
        assert main_response.status_code == 200
        assert main_response.json()["content"] == own_record.payload_text

        for path, claims in (
            (f"/internal/research-tasks/{session.id}/raw-records/{main_record.id}", {}),
            (own_path, {"actor": f"teammate:{uuid4()}"}),
            (own_path, {"kind": "main_assistant"}),
        ):
            denied = client.get(path, HTTP_AUTHORIZATION=f"Bearer {token(**claims)}")
            assert denied.status_code == 403

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_archive_status_distinguishes_historical_limited_from_object_incomplete(
        self,
        archive_store,
    ) -> None:

        tenant = create_tenant()
        member = create_user("member", tenant)
        session = create_session_row(member)
        repository = DjangoRawArchiveRepository()
        repository.append(
            RawArchiveDraft.historical(
                tenant_id=tenant.id,
                user_id=member.id,
                session_id=session.id,
                run_id="run-history",
                kind="historical.message",
                payload={"content": "仅现存字节"},
                now=datetime.now(UTC),
            )
        )
        historical_status = repository.status(tenant.id, session.id)
        assert historical_status.historical_limited is True
        assert historical_status.limited_count == 1
        assert historical_status.object_incomplete is False
        assert historical_status.raw_missing is True

        client = Client()
        login_client(client, member)
        listed = client.get(f"/api/sessions/{session.id}/raw-records").json()["status"]
        assert listed["historical_limited"] is True
        assert listed["object_incomplete"] is False
        assert listed["limited_count"] == 1
        assert listed["pending_count"] == 0

        # A staged-but-uncompleted object is an object-incompleteness problem, not
        # evidence that historical records were limited.
        fresh = create_session_row(member)
        RawArchiveRecord.objects.using("session").create(
            id=uuid4(),
            tenant_id=tenant.id,
            user_id=member.id,
            session_id=fresh.id,
            run_id="run-pending",
            sequence=2,
            actor_kind="main_assistant",
            actor_id="main",
            role="member",
            kind="tool.result",
            object_key="raw/pending.json",
            staging_key="raw-staging/pending.json",
            sha256="a" * 64,
            byte_length=1,
            source="raw_runtime",
            complete=False,
            integrity="pending",
            staged_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
        )
        pending_status = repository.status(tenant.id, fresh.id)
        assert pending_status.object_incomplete is True
        assert pending_status.pending_count == 1
        assert pending_status.historical_limited is False

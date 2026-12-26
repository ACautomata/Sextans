from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from adapter.db.session.models import Artifact as ArtifactRow
from adapter.db.session.models import HandoffDocument as HandoffDocumentRow
from adapter.db.session.models import Message as MessageRow
from adapter.db.session.models import Session as SessionRow
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.db.utils import load_backend
from django.test import override_settings


class HistoricalDatabase:
    def __init__(self) -> None:
        self.name = f"test_sextans_115_history_{uuid4().hex}"
        config = settings.DATABASES["default"]
        self.dsn = (
            f"host={config['HOST']} port={config['PORT']} "
            f"user={config['USER']} password={config['PASSWORD']}"
        )

    def create(self) -> None:
        with psycopg.connect(f"{self.dsn} dbname=postgres", autocommit=True) as postgres:
            postgres.execute(f'CREATE DATABASE "{self.name}"')
        with psycopg.connect(f"{self.dsn} dbname={self.name}", autocommit=True) as database:
            database.execute("CREATE SCHEMA session")
            database.execute("CREATE SCHEMA identity")

    @contextmanager
    def context(self) -> Iterator[None]:
        original = {alias: connections[alias] for alias in connections}
        connections.close_all()
        databases = {
            alias: {
                **config,
                "NAME": self.name,
                "TEST": {"MIRROR": None, "NAME": None},
            }
            for alias, config in settings.DATABASES.items()
        }
        try:
            with override_settings(DATABASES=databases):
                for alias, config in databases.items():
                    connections[alias] = load_backend(config["ENGINE"]).DatabaseWrapper(
                        config, alias
                    )
                yield
        finally:
            connections.close_all()
            for alias, connection in original.items():
                connections[alias] = connection

    def drop(self) -> None:
        with psycopg.connect(f"{self.dsn} dbname=postgres", autocommit=True) as postgres:
            postgres.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')


class TestResearchTaskMigration:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_empty_and_populated_databases_upgrade_and_roll_back_without_rewriting_history(
        self,
    ) -> None:
        empty, populated = HistoricalDatabase(), HistoricalDatabase()
        empty.create()
        populated.create()
        try:
            with empty.context():
                call_command("migrate", database="session", verbosity=0, interactive=False)
                call_command(
                    "migrate",
                    "session_db",
                    "0015_interrupt_resume",
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                call_command("migrate", database="session", verbosity=0, interactive=False)
            with populated.context():
                call_command(
                    "migrate",
                    "session_db",
                    "0015_interrupt_resume",
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                executor = MigrationExecutor(connections["session"])
                old_apps = executor.loader.project_state(
                    [("session_db", "0015_interrupt_resume")]
                ).apps
                OldSession = old_apps.get_model("session_db", "Session")
                OldMessage = old_apps.get_model("session_db", "Message")
                OldArtifact = old_apps.get_model("session_db", "Artifact")
                OldHandoff = old_apps.get_model("session_db", "HandoffDocument")
                tenant_id, user_id = uuid4(), uuid4()
                now = datetime.now(UTC)
                root_id, formulation_id, material_id, branch_id = (uuid4() for _ in range(4))
                message_id, artifact_id, handoff_id = uuid4(), uuid4(), uuid4()
                for session_id, stage, depth, parent_id in (
                    (root_id, "molecule", 0, None),
                    (formulation_id, "formulation", 1, root_id),
                    (material_id, "material", 2, formulation_id),
                    (branch_id, "formulation", 1, root_id),
                ):
                    OldSession.objects.using("session").create(
                        id=session_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        stage=stage,
                        title=f"历史{stage}",
                        status="active",
                        depth=depth,
                        parent_session_id=parent_id,
                        handoff_id=handoff_id if parent_id else None,
                        created_at=now,
                        updated_at=now,
                    )
                OldMessage.objects.using("session").create(
                    id=message_id,
                    tenant_id=tenant_id,
                    session_id=root_id,
                    seq=1,
                    role="user",
                    content=[{"type": "text", "text": "仅保留的截断历史副本"}],
                    created_at=now,
                )
                OldArtifact.objects.using("session").create(
                    id=artifact_id,
                    tenant_id=tenant_id,
                    session_id=root_id,
                    artifact_type="molecule_candidates",
                    title="旧候选分子",
                    summary="旧产物",
                    payload={"candidates": [{"molecule_id": "M1"}]},
                    created_at=now,
                )
                for index, to_session_id in enumerate((formulation_id, branch_id)):
                    OldHandoff.objects.using("session").create(
                        id=handoff_id if index == 0 else uuid4(),
                        tenant_id=tenant_id,
                        from_session_id=root_id,
                        to_session_id=to_session_id,
                        from_stage="molecule",
                        to_stage="formulation",
                        prompt="不可变历史交接",
                        payload={"candidates": [{"molecule_id": "M1"}]},
                        artifact_refs=[artifact_id],
                        status="confirmed",
                        created_at=now,
                        confirmed_at=now,
                    )

                call_command("migrate", database="session", verbosity=0, interactive=False)
                rows = {str(row.id): row for row in SessionRow.objects.using("session").all()}
                assert set(rows) == {
                    str(value) for value in (root_id, formulation_id, material_id, branch_id)
                }
                assert {row.kind for row in rows.values()} == {"legacy_stage"}
                assert str(rows[str(material_id)].parent_session_id) == str(formulation_id)
                assert MessageRow.objects.using("session").get(id=message_id).content == [
                    {"type": "text", "text": "仅保留的截断历史副本"}
                ]
                original = ArtifactRow.objects.using("session").get(id=artifact_id)
                assert original.payload["candidates"][0]["molecule_id"] == "M1"
                assert original.revision == 1
                handoffs = HandoffDocumentRow.objects.using("session").all()
                assert len(handoffs) == 2
                assert {str(row.to_session_id) for row in handoffs} == {
                    str(formulation_id),
                    str(branch_id),
                }
                assert all(row.prompt == "不可变历史交接" for row in handoffs)
                call_command(
                    "migrate",
                    "session_db",
                    "0015_interrupt_resume",
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                with connections["session"].cursor() as cursor:
                    cursor.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'session' AND table_name = 'session'"
                    )
                    assert "kind" not in {row[0] for row in cursor.fetchall()}
                call_command("migrate", database="session", verbosity=0, interactive=False)
        finally:
            connections.close_all()
            empty.drop()
            populated.drop()

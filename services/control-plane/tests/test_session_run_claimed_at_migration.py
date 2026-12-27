from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from test_research_task_migration import HistoricalDatabase


class TestSessionRunClaimedAtMigration:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_backfills_claimed_at_and_reverse_removes_column_without_touching_rows(
        self,
    ) -> None:
        database = HistoricalDatabase()
        database.create()
        try:
            with database.context():
                call_command(
                    "migrate",
                    "session_db",
                    "0012_audit_purge_function",
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                executor = MigrationExecutor(connections["session"])
                old_apps = executor.loader.project_state(
                    [("session_db", "0012_audit_purge_function")]
                ).apps
                OldSession = old_apps.get_model("session_db", "Session")
                tenant_id, user_id = uuid4(), uuid4()
                running_id, idle_id = uuid4(), uuid4()
                now = datetime.now(UTC).replace(microsecond=0)
                for session_id, run_state in ((running_id, "running"), (idle_id, "idle")):
                    OldSession.objects.using("session").create(
                        id=session_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        stage="molecule",
                        run_state=run_state,
                        depth=0,
                        created_at=now,
                        updated_at=now,
                    )

                call_command(
                    "migrate",
                    "session_db",
                    "0013_session_run_claimed_at",
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                with connections["session"].cursor() as cursor:
                    cursor.execute(
                        "SELECT id, run_claimed_at FROM session WHERE id IN (%s, %s)",
                        [running_id, idle_id],
                    )
                    rows = dict(cursor.fetchall())
                assert rows[running_id] == now
                assert rows[idle_id] is None

                call_command(
                    "migrate",
                    "session_db",
                    "0012_audit_purge_function",
                    database="session",
                    verbosity=0,
                    interactive=False,
                )
                with connections["session"].cursor() as cursor:
                    cursor.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'session' AND table_name = 'session'"
                    )
                    columns = {row[0] for row in cursor.fetchall()}
                    cursor.execute("SELECT count(*) FROM session")
                    count = cursor.fetchone()[0]
                assert "run_claimed_at" not in columns
                assert count == 2
        finally:
            connections.close_all()
            database.drop()

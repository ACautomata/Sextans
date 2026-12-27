from __future__ import annotations

from pathlib import Path

import operations.preflight
import pytest
import yaml
from operations.capacity import CapacityThresholds
from operations.preflight import (
    DatabaseProbe,
    OperationsMetrics,
    OperationsPreflight,
    ProjectionState,
)

ROOT = Path(__file__).resolve().parents[3]


class StubObjectStore:
    def __init__(self, exists: bool = True, writable: bool = True) -> None:
        self._exists = exists
        self._writable = writable

    def exists(self, bucket: str) -> bool:
        return self._exists

    def writable(self, bucket: str) -> bool:
        return self._writable

    def used_bytes(self, bucket: str) -> int:
        return 0

    def reconcile(self, bucket: str, records: list) -> dict[str, int]:
        return {"missing": 0, "hash": 0, "length": 0, "orphan": 0, "stale_staging": 0}


class EmptyOperationsDatabase:
    def snapshot(self) -> ProjectionState:
        return ProjectionState(0, 0, 0, 0, 0, 0)

    def archive_records(self) -> list:
        return []


class RecordingCursor:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, sql: str) -> None:
        self.calls += 1
        if self.calls == 4:
            assert "run_state IN ('idle', 'waiting', 'interrupted', 'cancelled')" in sql
            assert "waiting_for" in sql
            assert "MAIN_RUN_TRIGGERS" not in sql

    def fetchone(self):
        return [(0, 0, 0), (5,), (0,), (0,)][self.calls - 1]

    def __enter__(self) -> RecordingCursor:
        return self

    def __exit__(self, *args) -> None:
        return None


class StubDatabaseConnection:
    def cursor(self) -> RecordingCursor:
        return RecordingCursor()

    def __enter__(self) -> StubDatabaseConnection:
        return self

    def __exit__(self, *args) -> None:
        return None


class StubPsycopgConnector:
    def connect(self, conninfo: str) -> StubDatabaseConnection:
        return StubDatabaseConnection()


class TestIssue124Operations:
    def test_capacity_is_explicit_and_fails_closed_without_deletion(self) -> None:
        policy = CapacityThresholds.from_values(100, 200, expected_total=1_000)
        assert policy.evaluate(99) == {
            "status": "ok",
            "archive_writes_allowed": True,
            "used_bytes": 99,
            "warning_bytes": 100,
            "fail_closed_bytes": 200,
            "expected_total_bytes": 1_000,
            "automatic_deletion": False,
            "redis_expiry_is_retention_policy": False,
        }
        warning = policy.evaluate(100)
        assert warning["status"] == "warning"
        assert warning["archive_writes_allowed"] is False
        assert policy.evaluate(200)["status"] == "fail_closed"
        limited = CapacityThresholds.from_values(1_000, 2_000, 100).evaluate(90)
        assert limited["status"] == "fail_closed"
        assert limited["warning_bytes"] == 75
        with pytest.raises(ValueError):
            CapacityThresholds.from_values(0, 1)

    def test_monitoring_has_metadata_only_alerts_for_archive_memory_and_team_lag(self) -> None:
        rules = yaml.safe_load((ROOT / "deploy/monitoring/alerts.yml").read_text())
        alerts = {rule["alert"]: rule for group in rules["groups"] for rule in group["rules"]}
        required = {
            "SextansArchiveWriteFailures",
            "SextansArchiveWriteLatency",
            "SextansObjectCapacity",
            "SextansArchiveReconciliationAnomaly",
            "SextansInboxBacklog",
            "SextansOutboxBacklog",
            "SextansProjectionLag",
            "SextansCollaborationUnavailable",
            "SextansMemoryUnavailable",
            "SextansArchiveCapacityFailClosed",
        }
        assert required <= alerts.keys()
        for name in required:
            rendered = yaml.safe_dump(alerts[name])
            assert "payload" not in rendered
            assert "content" not in rendered
            assert "summary" not in rendered
        assert all("threshold" in alerts[name]["annotations"] for name in required)
        assert "capacity" in alerts["SextansObjectCapacity"]["annotations"]["action"]

    def test_compose_contains_isolated_operations_and_backup_checks(self) -> None:
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        service = compose["services"]["operations"]
        assert service["profiles"] == ["operations"]
        assert service["entrypoint"][-1].endswith("preflight.py")
        assert "./deploy/operations:/workspace/operations:ro" in service["volumes"]
        assert service["networks"] == ["internal"]
        for name in ("control-plane", "agent-runtime", "memory", "collaboration"):
            assert compose["services"][name]["networks"] == ["edge", "internal"]
        assert compose["services"]["postgres"]["networks"] == ["edge", "internal"]
        assert compose["services"]["redis"]["networks"] == ["edge", "internal"]
        assert compose["services"]["minio"]["networks"] == ["edge", "internal"]
        web_networks = compose["services"]["web"]["networks"]
        assert list(web_networks) == ["edge"]
        assert web_networks["edge"]["ipv4_address"] == "${WEB_EDGE_IP:-172.28.0.2}"

    def test_upgrade_and_offline_delivery_include_preflight_and_operations_image(self) -> None:
        upgrade = (ROOT / "deploy/upgrade/upgrade.sh").read_text()
        package = (ROOT / "deploy/offline/build_package.sh").read_text()
        assert "02-runtime-least-privilege.sql" in upgrade
        assert "--profile operations" in upgrade and "--no-deps" in upgrade
        assert '"sextans-operations:${VERSION}"' in package

    def test_all_services_are_explicitly_attached_to_named_networks(self) -> None:
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        assert all("networks" in service for service in compose["services"].values())

    def test_install_and_upgrade_apply_owner_grants_after_every_schema_migration(self) -> None:
        for relative in ("deploy/offline/install.sh", "deploy/upgrade/upgrade.sh"):
            script = (ROOT / relative).read_text()
            assert "for service in" in script
            assert "alembic upgrade head" in script
            grants = script.index("exec -T postgres sh -c", script.index("alembic upgrade head"))
            assert script.index("for service in") < grants
            assert script.index("alembic upgrade head") < grants
        sql = (ROOT / "deploy/compose/initdb/02-runtime-least-privilege.sql").read_text()
        assert "GRANT SELECT ON identity.user, session.session TO mcp_memory" in sql
        assert "GRANT SELECT ON mcp_memory.hot_note_current TO control_plane" in sql
        assert "GRANT SELECT ON mcp_memory.hot_note_revision TO control_plane" in sql

    def test_domain_migrations_grant_cross_schema_privileges_without_install_scripts(self) -> None:
        control_plane_grants = (
            ROOT
            / "services/control-plane/adapter/db/session/migrations"
            / "0029_runtime_least_privilege_grants.py"
        ).read_text()
        assert "EXECUTE 'GRANT SELECT ON identity.user TO mcp_memory'" in control_plane_grants
        assert "EXECUTE 'GRANT SELECT ON session.session TO mcp_memory'" in control_plane_grants
        assert (
            "GRANT SELECT, INSERT ON session.raw_archive_record TO agent_runtime"
            in control_plane_grants
        )
        assert (
            "GRANT UPDATE ON session.raw_archive_record TO control_plane"
            in control_plane_grants
        )
        assert (
            "REVOKE ALL ON session.raw_archive_record FROM mcp_memory_read"
            in control_plane_grants
        )
        memory_grants = (
            ROOT / "services/mcp/memory/migrations/versions/0002_memory_index.py"
        ).read_text()
        assert "GRANT SELECT ON mcp_memory.hot_note_current TO control_plane" in memory_grants
        assert "GRANT SELECT ON mcp_memory.hot_note_revision TO control_plane" in memory_grants

    def test_operational_compose_commands_explicitly_bind_the_isolated_project(self) -> None:
        for relative in (
            "deploy/backup/backup.sh",
            "deploy/backup/restore.sh",
            "deploy/offline/install.sh",
            "deploy/upgrade/upgrade.sh",
            "deploy/upgrade/rollback.sh",
        ):
            script = (ROOT / relative).read_text()
            for line in script.splitlines():
                if "docker compose " in line and not line.lstrip().startswith(("#", "printf")):
                    assert "docker compose -p" in line and "COMPOSE_PROJECT_NAME" in line, (
                        relative,
                        line,
                    )

    def test_preflight_fails_closed_for_missing_or_unwritable_object_store(self) -> None:
        thresholds = CapacityThresholds.from_values(100, 200)
        missing = OperationsPreflight(
            StubObjectStore(exists=False), EmptyOperationsDatabase(), thresholds
        ).evaluate()
        assert missing["status"] == "degraded"
        assert missing["capacity"]["archive_writes_allowed"] is False
        unwritable = OperationsPreflight(
            StubObjectStore(writable=False), EmptyOperationsDatabase(), thresholds
        ).evaluate()
        assert unwritable["status"] == "degraded"
        assert unwritable["checks"]["archive_bucket_writable"] is False
        assert "prompt" not in OperationsMetrics.render(unwritable)

    def test_database_preflight_counts_only_dispatchable_projection_lag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        connector = StubPsycopgConnector()
        monkeypatch.setattr(operations.preflight.psycopg, "connect", connector.connect)
        state = DatabaseProbe("postgresql://example.invalid/sextans").snapshot()
        assert state.inbox_backlog == 5
        assert state.projection_lag == 0

    def test_runtime_recovery_probe_is_read_only_and_explicitly_project_scoped(self) -> None:
        source = (ROOT / "deploy/backup/verify_recovery.py").read_text()
        probe = source[source.index("def verify_runtime_identity") :]
        probe = probe[: probe.index("def replay_processed_event")]
        command = probe[probe.index("[") : probe.index("],", probe.index("["))]
        assert '"-p"' in command and "self._project" in command
        assert '"/acceptance/runtime_recovery.py"' in probe
        assert ":/acceptance:ro" in probe
        assert ":/acceptance-evidence.json:ro" in probe
        assert "dir=self._compose_file.parent" in probe
        assert "evidence_file.chmod(0o644)" in probe
        assert "FLUSHALL" not in probe

    def test_preflight_compose_inspection_explicitly_selects_the_project(self) -> None:
        source = (ROOT / "deploy/operations/preflight.py").read_text()
        inspection = source[source.index("if args.compose_file:") :]
        inspection = inspection[: inspection.index("try:")]
        expected = '"-p",\n                    os.environ.get("COMPOSE_PROJECT_NAME", "sextans")'
        assert expected in inspection

    def test_offline_package_excludes_operational_backup_and_snapshot_data(self) -> None:
        script = (ROOT / "deploy/offline/build_package.sh").read_text(encoding="utf-8")
        assert "--exclude='deploy/backups'" in script
        assert "--exclude='deploy/restore-snapshots'" in script
        assert "--exclude='deploy/dist'" in script
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
        assert compose["services"]["redis"]["volumes"] == ["redisdata:/data"]
        assert "redisdata" in compose["volumes"]

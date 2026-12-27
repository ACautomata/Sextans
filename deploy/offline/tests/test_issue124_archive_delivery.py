from __future__ import annotations

from pathlib import Path

import yaml
from adapter.storage.archive import MinioRawArchiveStore

ROOT = Path(__file__).resolve().parents[3]


class ArchiveObject:
    def __init__(self, name: str) -> None:
        self.object_name = name


class RecordingArchiveClient:
    def list_objects(
        self, bucket: str, prefix: str = "", recursive: bool = False
    ) -> list[ArchiveObject]:
        assert recursive is True
        return [ArchiveObject("raw/tenant/task/id/hash.json")]


class TestIssue124ArchiveDelivery:
    def test_archive_bucket_is_initialized_versioned_and_isolated_ports_are_supported(
        self,
    ) -> None:
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        services = compose["services"]
        init = services["minio-init"]["entrypoint"][-1]
        assert "local/${MINIO_RAW_ARCHIVE_BUCKET:-runtime-archive}" in init
        assert "mc version enable local/${MINIO_RAW_ARCHIVE_BUCKET:-runtime-archive}" in init
        assert "raw-staging" not in init.lower()
        assert services["postgres"]["ports"] == ["127.0.0.1:${POSTGRES_HOST_PORT:-5432}:5432"]
        assert services["redis"]["ports"] == ["127.0.0.1:${REDIS_HOST_PORT:-6379}:6379"]
        assert services["minio"]["ports"] == [
            "127.0.0.1:${MINIO_HOST_PORT:-9000}:9000",
            "127.0.0.1:${MINIO_CONSOLE_HOST_PORT:-9001}:9001",
        ]
        assert services["control-plane"]["ports"] == [
            "127.0.0.1:${CONTROL_PLANE_HOST_PORT:-8000}:8000"
        ]
        assert services["web"]["ports"] == ["127.0.0.1:${WEB_HOST_PORT:-8080}:80"]
        assert "collaboration" not in services["agent-runtime"]["depends_on"]
        assert services["collaboration"]["healthcheck"]["test"][-1].endswith("/readyz')")

    def test_existing_runtime_role_cannot_inherit_delete_over_session_tables(self) -> None:
        initialization = (ROOT / "deploy/compose/initdb/01-schemas.sql").read_text()
        assert 'GRANT "agent_runtime_user"' not in initialization
        assert "GRANT agent_runtime TO" not in initialization
        upgrade = ROOT / "deploy/compose/initdb/02-runtime-least-privilege.sql"
        sql = upgrade.read_text().lower()
        assert "revoke delete, update, truncate, trigger" in sql
        assert "on all tables in schema session" in sql
        assert "grant select, insert on session.raw_archive_record" in sql
        assert "grant usage on schema session" in sql

    def test_runtime_role_can_read_authoritative_lookup_tables(self) -> None:
        def normalized(path: str) -> str:
            return " ".join((ROOT / path).read_text().split())

        sql = normalized("deploy/compose/initdb/02-runtime-least-privilege.sql")
        assert (
            "GRANT SELECT ON session.tool_call, session.artifact, session.session "
            "TO agent_runtime" in sql
        )
        assert "GRANT USAGE ON SCHEMA mcp_memory TO agent_runtime" in sql
        assert (
            "GRANT SELECT ON mcp_memory.hot_note_current, mcp_memory.memory_index_revision "
            "TO agent_runtime" in sql
        )
        session_migration = normalized(
            "services/control-plane/adapter/db/session/migrations/"
            "0027_authoritative_read_grants.py"
        )
        assert (
            "GRANT SELECT ON session.tool_call, session.artifact, session.session "
            "TO agent_runtime" in session_migration
        )
        memory_migration = normalized(
            "services/mcp/memory/migrations/versions/0003_authoritative_read_grants.py"
        )
        assert (
            "GRANT SELECT ON mcp_memory.hot_note_current, mcp_memory.memory_index_revision "
            "TO agent_runtime" in memory_migration
        )

    def test_archive_and_memory_health_are_readiness_checks_not_liveness_only(self) -> None:
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        for service, port in (("agent-runtime", 8001), ("memory", 8007)):
            command = compose["services"][service]["healthcheck"]["test"][-1]
            assert f"localhost:{port}/readyz" in command
        assert (ROOT / "deploy/compose/initdb/02-runtime-least-privilege.sql").exists()

    def test_control_plane_reconciliation_recurses_into_object_prefixes(self) -> None:
        assert MinioRawArchiveStore(
            RecordingArchiveClient(), "runtime-archive"
        ).list_keys("raw/tenant/task/") == ["raw/tenant/task/id/hash.json"]

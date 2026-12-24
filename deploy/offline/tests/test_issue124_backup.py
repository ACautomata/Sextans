from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from backup.manifest import BackupIntegrityError, BackupObjectManifest

ROOT = Path(__file__).resolve().parents[3]


def test_backup_manifest_seals_large_objects_and_explicit_consistency(tmp_path: Path) -> None:
    payload = b"complete-large-tool-result" * 50_000
    target = tmp_path / "minio/runtime-archive/raw/tenant/task/id/hash.json"
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    manifest = BackupObjectManifest.write(
        tmp_path,
        backup_id="20261224T000000Z",
        postgres_stop="2026-12-24T00:00:00+00:00",
        postgres_backup_label="20261224-000000F",
    )
    assert manifest["objects"] == [
        {
            "path": "minio/runtime-archive/raw/tenant/task/id/hash.json",
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
    ]
    assert "not a distributed transaction" in manifest["consistency"]["boundary"]
    assert BackupObjectManifest.verify(tmp_path)["backup_id"] == "20261224T000000Z"
    target.write_bytes(b"tampered")
    try:
        BackupObjectManifest.verify(tmp_path)
    except BackupIntegrityError as error:
        assert "checksum mismatch" in str(error)
    else:
        raise AssertionError("tampering must fail before restore stops services")


def test_backup_and_restore_use_immutable_sealed_backup_and_verification(tmp_path: Path) -> None:
    backup = (ROOT / "deploy/backup/backup.sh").read_text()
    restore = (ROOT / "deploy/backup/restore.sh").read_text()
    assert 'manifest.py" create' in backup
    assert "pgbackrest" in backup and "minio-mirror" in backup
    assert "pgbackrest --stanza=sextans stanza-create" in backup
    assert "--postgres-backup-label" in backup
    assert "run env BACKUP_DIR" not in backup
    assert 'manifest.py" show' in restore
    assert "verify_recovery.py" in restore
    assert "--verify-report" in restore
    assert "docker compose -f" in restore
    assert '--set="${PG_BACKUP_LABEL}"' in restore
    assert "--backup-label" in restore
    assert "COMPOSE_PROJECT_NAME" in restore
    for script in (
        ROOT / "deploy/backup/backup.sh",
        ROOT / "deploy/backup/restore.sh",
        ROOT / "deploy/upgrade/upgrade.sh",
        ROOT / "deploy/upgrade/rollback.sh",
    ):
        content = script.read_text()
        assert 'COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"' in content
        env_files = (
            'export COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$(dirname "${COMPOSE_FILE}")/.env}"'
        )
        assert env_files in content
    assert "VERIFY_CONTINUED_WORK" in restore
    assert "delivery_smoke" in (ROOT / "deploy/backup/verify_recovery.py").read_text()
    assert restore.count("FLUSHALL") == 1
    assert "verify_restore.py" in restore
    assert "restore-diagnostics/${SNAPSHOT_ID}" in restore
    assert "${BACKUP_DIR}/restore-diagnostics" not in restore


def test_delivery_smoke_waits_for_actual_terminal_archive_record() -> None:
    from backup.delivery_smoke import DeliverySmoke

    class Client:
        def __init__(self):
            self.calls = 0

        def request(self, method, path, payload=None):
            if method == "POST" and path == "/api/sessions":
                return {"session": {"id": "task-1"}}
            if method == "POST" and path == "/api/sessions/task-1/messages":
                return {"message": {"id": "input"}}
            if path == "/api/sessions/task-1/raw-records" and method == "GET":
                self.calls += 1
                return {
                    "records": [
                        {
                            "id": "teammate-terminal",
                            "kind": "run.completed",
                            "actor_kind": "teammate",
                            "payload": {"status": "completed"},
                        },
                        {
                            "id": "terminal",
                            "kind": "run.completed",
                            "actor_kind": "main_assistant",
                            "payload": {"status": "completed"},
                        },
                    ],
                    "status": {"archive": "complete"},
                }
            raise AssertionError((method, path))

    class Evidence:
        def __init__(self, client):
            pass

        def capture(self, task_id):
            return {
                "task_id": task_id,
                "hot_note": {"note": {"version": 1}},
                "memory_indexes": {"indexes": [{}]},
                "teammates": {"teammates": [{"status": "completed"}, {"status": "completed"}]},
                "team_board": {"tasks": [{}, {}], "messages": [{}, {}]},
                "declarations": {"declaration-1": {"kind": "mcp.declaration"}},
                "declaration_decisions": {"decision-1": {"kind": "mcp.declaration.decision"}},
                "indexed_raw": {"raw-1": {"text": "actual result"}},
                "reconciliation": {"anomalies": []},
            }

    import backup.delivery_smoke

    original = backup.delivery_smoke.PublicRecoveryEvidence
    backup.delivery_smoke.PublicRecoveryEvidence = Evidence
    try:
        assert DeliverySmoke(Client()).run("delivery", 1)["task_id"] == "task-1"
    finally:
        backup.delivery_smoke.PublicRecoveryEvidence = original


def test_delivery_smoke_does_not_accept_teammate_or_failed_main_terminal() -> None:
    from backup.delivery_smoke import DeliverySmoke
    from backup.verify_recovery import RecoveryVerificationError

    class Client:
        def request(self, method, path, payload=None):
            if method == "POST" and path == "/api/sessions":
                return {"session": {"id": "task-1"}}
            if method == "POST" and path == "/api/sessions/task-1/messages":
                return {"message": {"id": "input"}}
            if path == "/api/sessions/task-1/raw-records" and method == "GET":
                return {
                    "records": [
                        {
                            "id": "failed-main",
                            "kind": "run.completed",
                            "actor_kind": "main_assistant",
                            "payload": {"status": "error"},
                        },
                        {
                            "id": "teammate-terminal",
                            "kind": "run.completed",
                            "actor_kind": "teammate",
                            "payload": {"status": "completed"},
                        },
                    ],
                    "status": {"archive": "complete"},
                }
            raise AssertionError((method, path))

    try:
        DeliverySmoke(Client()).run("delivery", 0)
    except RecoveryVerificationError as error:
        assert "public run did not complete" in str(error)
    else:
        raise AssertionError("a failed main run or teammate terminal is not successful delivery")


def test_public_evidence_client_honors_rate_limit_without_changing_server_policy(
    monkeypatch,
) -> None:
    import io
    import urllib.error

    from backup.verify_recovery import ApiClient

    client = ApiClient.__new__(ApiClient)
    client.base_url = "http://127.0.0.1:8000"
    client._csrf = ""
    attempts = 0
    waits = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"ok":true}'

    def open(_request, timeout):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.HTTPError(
                _request.full_url, 429, "limited", {"Retry-After": "7"}, io.BytesIO()
            )
        return Response()

    client._opener = type("Opener", (), {"open": staticmethod(open)})()
    client._cookies = []
    monkeypatch.setattr("backup.verify_recovery.time.sleep", waits.append)
    assert client.request("GET", "/api/sessions/task/raw-records") == {"ok": True}
    assert attempts == 2
    assert waits == [7.0]


def test_restored_object_verification_checks_size_hash_and_paths() -> None:
    from operations.verify_restore import RestoredObjectVerification

    class Response:
        def stream(self, _size):
            yield b"sealed"
            yield b" bytes"

        def close(self):
            pass

        def release_conn(self):
            pass

    class Client:
        def get_object(self, bucket, key):
            assert (bucket, key) == ("runtime-archive", "raw/tenant/record.json")
            return Response()

    manifest = {
        "objects": [
            {
                "path": "minio/runtime-archive/raw/tenant/record.json",
                "size": 12,
                "sha256": hashlib.sha256(b"sealed bytes").hexdigest(),
            }
        ]
    }
    assert RestoredObjectVerification(Client()).verify(manifest)["verified_objects"] == 1
    manifest["objects"][0]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="differs from sealed manifest"):
        RestoredObjectVerification(Client()).verify(manifest)
    manifest["objects"][0]["path"] = "minio/../other/raw/object"
    with pytest.raises(ValueError, match="invalid sealed object path"):
        RestoredObjectVerification(Client()).verify(manifest)

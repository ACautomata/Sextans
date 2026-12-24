from __future__ import annotations

import hashlib
from pathlib import Path

from backup.manifest import BackupIntegrityError, BackupObjectManifest

ROOT = Path(__file__).resolve().parents[3]


def test_backup_manifest_seals_large_objects_and_explicit_consistency(tmp_path: Path) -> None:
    payload = b"complete-large-tool-result" * 50_000
    target = tmp_path / "minio/runtime-archive/raw/tenant/task/id/hash.json"
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    manifest = BackupObjectManifest.write(
        tmp_path, backup_id="20261224T000000Z", postgres_stop="2026-12-24T00:00:00+00:00"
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
    assert 'manifest.py" verify' in restore
    assert "verify_recovery.py" in restore
    assert "--verify-report" in restore
    assert "docker compose -f" in restore
    assert "COMPOSE_PROJECT_NAME" in restore
    assert "VERIFY_CONTINUED_WORK" in restore
    assert "delivery_smoke" in (ROOT / "deploy/backup/verify_recovery.py").read_text()
    assert restore.count("FLUSHALL") == 1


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
                    "records": [{"id": "terminal", "kind": "run.completed"}],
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
                "teammates": {"teammates": [{}]},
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

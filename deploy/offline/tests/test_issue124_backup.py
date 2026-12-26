from __future__ import annotations

import hashlib
import json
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
    assert "docker compose -p" in restore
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
    assert 'PYTHONPATH="${ROOT_DIR}/deploy${PYTHONPATH:+:${PYTHONPATH}}"' in restore
    verification = (ROOT / "deploy/backup/verify_recovery.py").read_text()
    assert "delivery_smoke" in verification
    # review_confirmation.reviews is jsonb; json_array_elements fails on real PostgreSQL.
    assert "jsonb_array_elements(reviews)" in verification
    assert restore.count("FLUSHALL") == 1
    assert "verify_restore.py" in restore
    assert "restore-diagnostics/${SNAPSHOT_ID}" in restore
    assert "${BACKUP_DIR}/restore-diagnostics" not in restore


def test_delivery_smoke_waits_for_actual_terminal_archive_record(monkeypatch) -> None:
    from backup.delivery_smoke import DeliverySmoke

    monkeypatch.setattr("backup.delivery_smoke.time.sleep", lambda _seconds: None)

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


def test_delivery_smoke_waits_until_terminal_archive_records_stabilize(monkeypatch) -> None:
    from backup.delivery_smoke import DeliverySmoke

    class Client:
        def __init__(self):
            self.reads = 0

        def request(self, method, path, payload=None):
            if method == "POST" and path == "/api/sessions":
                return {"session": {"id": "task-1"}}
            if method == "POST" and path == "/api/sessions/task-1/messages":
                return {"message": {"id": "input"}}
            if path == "/api/sessions/task-1/raw-records" and method == "GET":
                self.reads += 1
                terminal_id = "terminal-early" if self.reads == 1 else "terminal-late"
                return {
                    "records": [
                        {
                            "id": terminal_id,
                            "kind": "run.completed",
                            "actor_kind": "main_assistant",
                            "payload": {"status": "completed"},
                        }
                    ],
                    "status": {"archive": "complete"},
                }
            raise AssertionError((method, path))

    captures = []

    class Evidence:
        def __init__(self, client):
            pass

        def capture(self, task_id):
            captures.append((task_id, client.reads))
            return {
                "task_id": task_id,
                "hot_note": {"note": {"version": 1}},
                "memory_indexes": {"indexes": [{}]},
                "teammates": {"teammates": [{"status": "completed"}, {"status": "completed"}]},
                "team_board": {"tasks": [{}, {}], "messages": [{}, {}]},
                "declarations": {"declaration-1": {}},
                "declaration_decisions": {"decision-1": {}},
                "indexed_raw": {"raw-1": {}},
                "reconciliation": {"anomalies": []},
            }

    client = Client()
    monkeypatch.setattr("backup.delivery_smoke.PublicRecoveryEvidence", Evidence)
    monkeypatch.setattr("backup.delivery_smoke.time.sleep", lambda _seconds: None)
    assert DeliverySmoke(client).run("delivery", 1)["task_id"] == "task-1"
    assert client.reads == 3
    assert captures == [("task-1", 3)]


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


def test_confirmation_smoke_replays_each_distinct_public_decision(monkeypatch) -> None:
    from backup.delivery_smoke import DeliverySmoke

    class Client:
        def __init__(self):
            self.resumes = 0
            self.confirmations = []
            self.reads = 0

        def request(self, method, path, payload=None, *, headers=None):
            if method == "POST" and path == "/api/sessions":
                return {"session": {"id": "task-1"}}
            if method == "PATCH" and path == "/api/sessions/task-1/review-mode":
                assert payload == {"mode": "manual"}
                return {"session": {"review_mode": "manual"}}
            if method == "POST" and path == "/api/sessions/task-1/messages":
                return {"message": {"id": "input"}}
            if method == "GET" and path == "/api/sessions/task-1/raw-records":
                self.reads += 1
                records = []
                if self.reads >= 1:
                    records.extend(
                        (
                            {
                                "id": "gate-1-record",
                                "kind": "interrupt.requested",
                                "actor_kind": "main_assistant",
                                "payload": {"interrupt_id": "gate-1"},
                            },
                            {
                                "id": "resolved-1",
                                "kind": "interrupt.resolved",
                                "actor_kind": "main_assistant",
                                "payload": {"interrupt_id": "gate-1"},
                            },
                        )
                    )
                if self.reads >= 2:
                    records.extend(
                        (
                            {
                                "id": "confirmed-1",
                                "kind": "interrupt.confirmed",
                                "actor_kind": "main_assistant",
                                "payload": {"interrupt_id": "gate-1"},
                            },
                            {
                                "id": "gate-2-record",
                                "kind": "interrupt.requested",
                                "actor_kind": "main_assistant",
                                "payload": {"interrupt_id": "gate-2"},
                            },
                        )
                    )
                if self.reads >= 3:
                    records.extend(
                        (
                            {
                                "id": "confirmed-2",
                                "kind": "interrupt.confirmed",
                                "actor_kind": "main_assistant",
                                "payload": {"interrupt_id": "gate-2"},
                            },
                            {
                                "id": "resolved-2",
                                "kind": "interrupt.resolved",
                                "actor_kind": "main_assistant",
                                "payload": {"interrupt_id": "gate-2"},
                            },
                            {
                                "id": "terminal",
                                "kind": "run.completed",
                                "actor_kind": "main_assistant",
                                "payload": {"status": "completed"},
                            },
                        )
                    )
                return {"records": records, "status": {"archive": "complete"}}
            if method == "POST" and "/interrupts/gate-" in path:
                self.resumes += 1
                self.confirmations.append((path, payload, headers))
                return {"run_id": "resume-run-1"}
            raise AssertionError((method, path, payload))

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
                "declarations": {"declaration-1": {}},
                "declaration_decisions": {"decision-1": {}},
                "indexed_raw": {"raw-1": {}},
                "reconciliation": {"anomalies": []},
                "confirmation_receipts": [
                    {"confirmation_id": "confirmation-1", "interrupt_id": "gate-1"},
                    {"confirmation_id": "confirmation-2", "interrupt_id": "gate-2"},
                ],
            }

    class Durable:
        def capture_identity(self, task_id, confirmations):
            assert task_id == "task-1"
            assert len(confirmations) == 2
            return '{"confirmations": []}'

    client = Client()
    monkeypatch.setattr("backup.delivery_smoke.PublicRecoveryEvidence", Evidence)
    monkeypatch.setattr("backup.delivery_smoke.time.sleep", lambda _seconds: None)
    evidence = DeliverySmoke(client, Durable()).run("delivery", 1, with_confirmation=True)
    assert evidence["durable_identity_json"] == '{"confirmations": []}'
    assert client.resumes == 4
    assert client.confirmations[0] == client.confirmations[1]
    assert client.confirmations[2] == client.confirmations[3]
    assert client.confirmations[0][2] == {"Idempotency-Key": "issue124-confirmation-task-1-gate-1"}
    assert client.confirmations[2][2] == {"Idempotency-Key": "issue124-confirmation-task-1-gate-2"}


def test_runtime_recovery_uses_actor_work_identity_and_rejects_lease_replay() -> None:
    import asyncio
    from dataclasses import dataclass

    from backup.runtime_recovery import RuntimeRecoveryProbe

    @dataclass(frozen=True)
    class Receipt:
        run_id: str
        interrupt_id: str
        actor_id: str

    class Operations:
        def __init__(self):
            self.claims = []
            self.rows = {
                ("call-a", "task-1", "teammate:a", "work-a"): type(
                    "Operation",
                    (),
                    {
                        "operation_id": "operation-a",
                        "tool_call_id": "call-a",
                        "tool_name": "search_compounds",
                        "status": "completed",
                        "run_id": "run-a",
                        "actor_kind": "teammate",
                        "actor_id": "teammate:a",
                        "work_id": "work-a",
                        "output": {"result": "sealed"},
                    },
                )(),
                ("resume:task-1:teammate:a:key-a", "task-1", "teammate:a", ""): type(
                    "Operation",
                    (),
                    {
                        "output": {
                            "run_id": "resume-a",
                            "interrupt_id": "gate-a",
                            "actor_id": "teammate:a",
                        }
                    },
                )(),
            }

        async def get_by_tool_call_async(self, call, *, session_id, actor_id, work_id=""):
            return self.rows.get((call, session_id, actor_id, work_id))

        async def claim_delivery(self, operation_id, receipt_id):
            self.claims.append((operation_id, receipt_id))
            return False

    class Receipts:
        async def get_by_interrupt(self, session_id, interrupt_id, actor_id):
            assert (session_id, interrupt_id, actor_id) == ("task-1", "gate-a", "teammate:a")
            return Receipt("resume-a", "gate-a", "teammate:a")

    public = {
        "confirmation_id": "confirmation-a",
        "confirmation_version": 1,
        "resolved_version": 2,
        "decided_by": "user-a",
        "interrupt_id": "gate-a",
        "actor_kind": "teammate",
        "actor_id": "teammate:a",
        "run_id": "run-gate-a",
        "tool_call_ids": ["call-a"],
        "resume_run_id": "resume-a",
        "idempotency_key": "key-a",
    }
    operation = {
        key: getattr(Operations().rows[("call-a", "task-1", "teammate:a", "work-a")], key)
        for key in (
            "operation_id",
            "tool_call_id",
            "tool_name",
            "status",
            "run_id",
            "actor_kind",
            "actor_id",
            "work_id",
            "output",
        )
    }
    durable = {
        "confirmations": [
            {
                **public,
                "resume_run_id": "resume-a",
                "idempotency_key": "key-a",
                "status": "resolved",
                "resolved_version": 2,
            }
        ],
        "operations": [operation],
        "leases": [{"operation_id": "operation-a", "receipt_id": "delivery-a"}],
    }
    operations = Operations()
    result = asyncio.run(
        RuntimeRecoveryProbe(operations, Receipts()).verify(
            {
                "task_id": "task-1",
                "confirmation_receipts": [public],
                "durable_identity_json": json.dumps(durable),
            }
        )
    )
    assert result["actor_work_operations"][0]["work_id"] == "work-a"
    assert result["duplicate_external_effects"] == 0
    assert operations.claims == [("operation-a", "issue124-restore-probe:operation-a")]


def test_runtime_recovery_fails_if_delivered_lease_can_be_reclaimed() -> None:
    import asyncio

    from backup.runtime_recovery import RuntimeRecoveryError, RuntimeRecoveryProbe

    class Operations:
        async def claim_delivery(self, operation_id, receipt_id):
            return True

        async def get_by_tool_call_async(self, call, *, session_id, actor_id, work_id=""):
            return type(
                "Operation",
                (),
                {"output": {"run_id": "resume-a", "interrupt_id": "gate-a", "actor_id": "main"}},
            )()

    class Receipts:
        async def get_by_interrupt(self, session_id, interrupt_id, actor_id):
            return type(
                "Receipt", (), {"run_id": "resume-a", "interrupt_id": "gate-a", "actor_id": "main"}
            )()

    durable_row = {
        "confirmation_id": "confirmation-a",
        "interrupt_id": "gate-a",
        "actor_id": "main",
        "resume_run_id": "resume-a",
        "idempotency_key": "key-a",
    }
    public = {
        **durable_row,
        "confirmation_version": 1,
        "resolved_version": 2,
        "decided_by": "user-a",
        "actor_kind": "main_assistant",
        "run_id": "original-run",
        "tool_call_ids": ["call-a"],
    }
    durable_row = {
        **public,
        "status": "resolved",
    }
    durable = {
        "confirmations": [
            {
                **durable_row,
            }
        ],
        "operations": [],
        "leases": [{"operation_id": "operation-a"}],
    }
    with pytest.raises(RuntimeRecoveryError, match="duplicate delivery"):
        asyncio.run(
            RuntimeRecoveryProbe(Operations(), Receipts()).verify(
                {
                    "task_id": "task-1",
                    "confirmation_receipts": [public],
                    "durable_identity_json": json.dumps(durable),
                }
            )
        )

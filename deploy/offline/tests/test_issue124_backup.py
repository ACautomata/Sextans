from __future__ import annotations

import asyncio
import hashlib
import io
import json
import urllib.error
from dataclasses import asdict, dataclass
from pathlib import Path

import pytest
from backup.delivery_smoke import DeliverySmoke
from backup.manifest import BackupIntegrityError, BackupObjectManifest
from backup.runtime_recovery import RuntimeRecoveryError, RuntimeRecoveryProbe
from backup.verification_common import RecoveryVerificationError
from backup.verify_recovery import ApiClient
from operations.verify_restore import RestoredObjectVerification

ROOT = Path(__file__).resolve().parents[3]


class CompletedRecoveryEvidence:
    def __init__(self, client) -> None:
        self._client = client

    def capture(self, task_id: str) -> dict:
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


class RecordingRecoveryEvidence:
    def __init__(self, client) -> None:
        self._client = client

    def capture(self, task_id: str) -> dict:
        self._client.captures.append((task_id, self._client.reads))
        return CompletedRecoveryEvidence(self._client).capture(task_id)


class ConfirmationRecoveryEvidence:
    def __init__(self, client) -> None:
        self._client = client

    def capture(self, task_id: str) -> dict:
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


class SleepRecorder:
    def __init__(self) -> None:
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


class StableTerminalDeliveryClient:
    def __init__(self) -> None:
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


class StabilizingTerminalDeliveryClient:
    def __init__(self) -> None:
        self.reads = 0
        self.captures: list[tuple[str, int]] = []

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


class FailedTerminalDeliveryClient:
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


class ConfirmationReplayClient:
    def __init__(self) -> None:
        self.resumes = 0
        self.confirmations: list[tuple[str, dict, dict | None]] = []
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


class ConfirmationDurableProbe:
    def capture_identity(self, task_id: str, confirmations: list[dict]) -> str:
        assert task_id == "task-1"
        assert len(confirmations) == 2
        return '{"confirmations": []}'


class JsonHttpResponse:
    def __enter__(self) -> JsonHttpResponse:
        return self

    def __exit__(self, *args) -> None:
        return None

    def read(self) -> bytes:
        return b'{"ok":true}'


class RateLimitOnceOpener:
    def __init__(self) -> None:
        self.attempts = 0

    def open(self, request, timeout):
        self.attempts += 1
        if self.attempts == 1:
            raise urllib.error.HTTPError(
                request.full_url, 429, "limited", {"Retry-After": "7"}, io.BytesIO()
            )
        return JsonHttpResponse()


class StreamedObjectResponse:
    def stream(self, _size):
        yield b"sealed"
        yield b" bytes"

    def close(self) -> None:
        pass

    def release_conn(self) -> None:
        pass


class RestoredObjectClient:
    def get_object(self, bucket, key):
        assert (bucket, key) == ("runtime-archive", "raw/tenant/record.json")
        return StreamedObjectResponse()


@dataclass(frozen=True)
class ResumeReceipt:
    run_id: str
    interrupt_id: str
    actor_id: str


@dataclass(frozen=True)
class RecordedOperation:
    operation_id: str = ""
    tool_call_id: str = ""
    tool_name: str = ""
    status: str = ""
    run_id: str = ""
    actor_kind: str = ""
    actor_id: str = ""
    work_id: str = ""
    output: dict | None = None


class RuntimeRecoveryOperations:
    def __init__(self) -> None:
        self.claims: list[tuple[str, str]] = []
        self.rows = {
            ("call-a", "task-1", "teammate:a", "work-a"): RecordedOperation(
                operation_id="operation-a",
                tool_call_id="call-a",
                tool_name="search_compounds",
                status="completed",
                run_id="run-a",
                actor_kind="teammate",
                actor_id="teammate:a",
                work_id="work-a",
                output={"result": "sealed"},
            ),
            ("resume:task-1:teammate:a:key-a", "task-1", "teammate:a", ""): RecordedOperation(
                output={"run_id": "resume-a", "interrupt_id": "gate-a", "actor_id": "teammate:a"}
            ),
        }

    async def get_by_tool_call_async(self, call, *, session_id, actor_id, work_id=""):
        return self.rows.get((call, session_id, actor_id, work_id))

    async def claim_delivery(self, operation_id, receipt_id):
        self.claims.append((operation_id, receipt_id))
        return False


class RuntimeRecoveryReceipts:
    async def get_by_interrupt(self, session_id, interrupt_id, actor_id):
        assert (session_id, interrupt_id, actor_id) == ("task-1", "gate-a", "teammate:a")
        return ResumeReceipt("resume-a", "gate-a", "teammate:a")


class ReclaimableRuntimeOperations:
    async def claim_delivery(self, operation_id, receipt_id):
        return True

    async def get_by_tool_call_async(self, call, *, session_id, actor_id, work_id=""):
        return RecordedOperation(
            output={"run_id": "resume-a", "interrupt_id": "gate-a", "actor_id": "main"}
        )


class ReclaimableRuntimeReceipts:
    async def get_by_interrupt(self, session_id, interrupt_id, actor_id):
        return ResumeReceipt("resume-a", "gate-a", "main")


class TestIssue124Backup:
    def test_backup_manifest_seals_large_objects_and_explicit_consistency(
        self, tmp_path: Path
    ) -> None:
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

    def test_backup_and_restore_use_immutable_sealed_backup_and_verification(
        self, tmp_path: Path
    ) -> None:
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

    def test_delivery_smoke_waits_for_actual_terminal_archive_record(self, monkeypatch) -> None:
        monkeypatch.setattr("backup.delivery_smoke.time.sleep", SleepRecorder())
        monkeypatch.setattr(
            "backup.delivery_smoke.PublicRecoveryEvidence", CompletedRecoveryEvidence
        )
        assert (
            DeliverySmoke(StableTerminalDeliveryClient()).run("delivery", 1)["task_id"]
            == "task-1"
        )

    def test_delivery_smoke_waits_until_terminal_archive_records_stabilize(
        self, monkeypatch
    ) -> None:
        client = StabilizingTerminalDeliveryClient()
        monkeypatch.setattr(
            "backup.delivery_smoke.PublicRecoveryEvidence", RecordingRecoveryEvidence
        )
        monkeypatch.setattr("backup.delivery_smoke.time.sleep", SleepRecorder())
        assert DeliverySmoke(client).run("delivery", 1)["task_id"] == "task-1"
        assert client.reads == 3
        assert client.captures == [("task-1", 3)]

    def test_delivery_smoke_does_not_accept_teammate_or_failed_main_terminal(self) -> None:
        with pytest.raises(RecoveryVerificationError, match="public run did not complete"):
            DeliverySmoke(FailedTerminalDeliveryClient()).run("delivery", 0)

    def test_public_evidence_client_honors_rate_limit_without_changing_server_policy(
        self, monkeypatch
    ) -> None:
        client = ApiClient.__new__(ApiClient)
        client.base_url = "http://127.0.0.1:8000"
        client._csrf = ""
        opener = RateLimitOnceOpener()
        client._opener = opener
        client._cookies = []
        sleeper = SleepRecorder()
        monkeypatch.setattr("backup.verify_recovery.time.sleep", sleeper)
        assert client.request("GET", "/api/sessions/task/raw-records") == {"ok": True}
        assert opener.attempts == 2
        assert sleeper.waits == [7.0]

    def test_restored_object_verification_checks_size_hash_and_paths(self) -> None:
        manifest = {
            "objects": [
                {
                    "path": "minio/runtime-archive/raw/tenant/record.json",
                    "size": 12,
                    "sha256": hashlib.sha256(b"sealed bytes").hexdigest(),
                }
            ]
        }
        verified = RestoredObjectVerification(RestoredObjectClient()).verify(manifest)
        assert verified["verified_objects"] == 1
        manifest["objects"][0]["sha256"] = "0" * 64
        with pytest.raises(ValueError, match="differs from sealed manifest"):
            RestoredObjectVerification(RestoredObjectClient()).verify(manifest)
        manifest["objects"][0]["path"] = "minio/../other/raw/object"
        with pytest.raises(ValueError, match="invalid sealed object path"):
            RestoredObjectVerification(RestoredObjectClient()).verify(manifest)

    def test_confirmation_smoke_replays_each_distinct_public_decision(self, monkeypatch) -> None:
        client = ConfirmationReplayClient()
        monkeypatch.setattr(
            "backup.delivery_smoke.PublicRecoveryEvidence", ConfirmationRecoveryEvidence
        )
        monkeypatch.setattr("backup.delivery_smoke.time.sleep", SleepRecorder())
        evidence = DeliverySmoke(client, ConfirmationDurableProbe()).run(
            "delivery", 1, with_confirmation=True
        )
        assert evidence["durable_identity_json"] == '{"confirmations": []}'
        assert client.resumes == 4
        assert client.confirmations[0] == client.confirmations[1]
        assert client.confirmations[2] == client.confirmations[3]
        assert client.confirmations[0][2] == {
            "Idempotency-Key": "issue124-confirmation-task-1-gate-1"
        }
        assert client.confirmations[2][2] == {
            "Idempotency-Key": "issue124-confirmation-task-1-gate-2"
        }

    def test_runtime_recovery_uses_actor_work_identity_and_rejects_lease_replay(self) -> None:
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
        operations = RuntimeRecoveryOperations()
        operation = asdict(operations.rows[("call-a", "task-1", "teammate:a", "work-a")])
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
        result = asyncio.run(
            RuntimeRecoveryProbe(operations, RuntimeRecoveryReceipts()).verify(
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

    def test_runtime_recovery_fails_if_delivered_lease_can_be_reclaimed(self) -> None:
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
                RuntimeRecoveryProbe(
                    ReclaimableRuntimeOperations(), ReclaimableRuntimeReceipts()
                ).verify(
                    {
                        "task_id": "task-1",
                        "confirmation_receipts": [public],
                        "durable_identity_json": json.dumps(durable),
                    }
                )
            )

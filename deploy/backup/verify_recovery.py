from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class RecoveryVerificationError(RuntimeError):
    pass


@dataclass
class ApiClient:
    base_url: str
    username: str
    password: str

    def __post_init__(self) -> None:
        self._cookies = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookies)
        )
        self._csrf = ""
        self.request("GET", "/api/auth/me")
        self.request(
            "POST", "/api/auth/login", {"username": self.username, "password": self.password}
        )

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        return self._request_with_retry(method, path, payload)

    def _request_with_retry(self, method: str, path: str, payload: Any) -> Any:
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
            if self._csrf:
                headers["X-CSRFToken"] = self._csrf
        request = urllib.request.Request(
            self.base_url.rstrip("/") + path, data=data, headers=headers, method=method
        )
        for attempt in range(6):
            try:
                with self._opener.open(request, timeout=30) as response:
                    raw = response.read()
                    for cookie in self._cookies:
                        if cookie.name == "csrftoken":
                            self._csrf = cookie.value
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as error:
                if error.code == 429 and attempt < 5:
                    try:
                        retry_after = float(error.headers.get("Retry-After", "1"))
                    except ValueError:
                        retry_after = 1.0
                    time.sleep(max(1.0, min(retry_after, 60.0)))
                    continue
                raise RecoveryVerificationError(
                    f"public API {method} {path} returned {error.code}"
                ) from error
        raise RecoveryVerificationError(f"public API {method} {path} retry budget exhausted")

    def raw(self, path: str) -> bytes:
        request = urllib.request.Request(self.base_url.rstrip("/") + path)
        for attempt in range(6):
            try:
                with self._opener.open(request, timeout=30) as response:
                    return response.read()
            except urllib.error.HTTPError as error:
                if error.code == 429 and attempt < 5:
                    try:
                        retry_after = float(error.headers.get("Retry-After", "1"))
                    except ValueError:
                        retry_after = 1.0
                    time.sleep(max(1.0, min(retry_after, 60.0)))
                    continue
                raise RecoveryVerificationError(
                    f"public raw read {path} returned {error.code}"
                ) from error
        raise RecoveryVerificationError(f"public raw read {path} retry budget exhausted")


class PublicRecoveryEvidence:
    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def capture(self, task_id: str, record_id: str = "", teammate_id: str = "") -> dict[str, Any]:
        listed = self._client.request("GET", f"/api/sessions/{task_id}/raw-records")
        records = listed["records"]
        if not records:
            raise RecoveryVerificationError("no complete raw record is publicly readable")
        verified = {}
        for row in records:
            detail = self._client.request(
                "GET", f"/api/sessions/{task_id}/raw-records/{row['id']}"
            )["record"]
            raw = self._client.raw(f"/api/sessions/{task_id}/raw-records/{row['id']}/raw")
            if (
                hashlib.sha256(raw).hexdigest() != detail["sha256"]
                or len(raw) != len(detail["payload_text"].encode())
                or detail["payload_text"].encode() != raw
                or detail["integrity"] != "complete"
            ):
                raise RecoveryVerificationError(f"raw content differs: {row['id']}")
            verified[row["id"]] = {
                "sequence": row["sequence"],
                "kind": row["kind"],
                "sha256": detail["sha256"],
                "byte_length": len(raw),
                "payload": detail["payload"],
            }
        selected = next((row for row in records if row["id"] == record_id), records[-1])
        detail = self._client.request(
            "GET", f"/api/sessions/{task_id}/raw-records/{selected['id']}"
        )["record"]
        raw = self._client.raw(f"/api/sessions/{task_id}/raw-records/{selected['id']}/raw")
        sequences = [row["sequence"] for row in records]
        if sequences != sorted(sequences) or len(sequences) != len(set(sequences)):
            raise RecoveryVerificationError("task sequence is not monotonic and unique")
        note = self._client.request("GET", f"/api/sessions/{task_id}/hot-note")
        history = self._client.request("GET", f"/api/sessions/{task_id}/hot-note/history")
        indexes = self._client.request("GET", f"/api/sessions/{task_id}/memory-indexes")
        teammates = self._client.request("GET", f"/api/sessions/{task_id}/teammates")
        team_board = self._client.request("GET", f"/api/sessions/{task_id}/team-board")
        indexed_raw = {}
        for index in indexes.get("indexes", []):
            for reference in index.get("record_refs", []):
                record = verified.get(reference["record_id"])
                if record is None or record["sha256"] != reference["sha256"]:
                    raise RecoveryVerificationError("index raw reference hash differs")
                indexed_raw[reference["record_id"]] = record["payload"]
        for item in [*team_board.get("tasks", []), *team_board.get("messages", [])]:
            for reference in item.get("record_refs", []):
                record_id = str(reference).removeprefix("raw:")
                record = verified.get(record_id)
                if record is None:
                    raise RecoveryVerificationError("board raw reference is not publicly readable")
                indexed_raw[record_id] = record["payload"]
        anomalies = self._client.request(
            "GET", f"/api/sessions/{task_id}/raw-records/reconciliation"
        )
        declarations = {
            record_id: record
            for record_id, record in verified.items()
            if record["kind"] == "mcp.declaration"
        }
        declaration_decisions = {
            record_id: record
            for record_id, record in verified.items()
            if record["kind"] == "mcp.declaration.decision"
        }
        return {
            "task_id": task_id,
            "record_id": selected["id"],
            "sequence": selected["sequence"],
            "sha256": detail["sha256"],
            "byte_length": len(raw),
            "payload": detail["payload"],
            "hot_note": note,
            "hot_note_history": history,
            "memory_indexes": indexes,
            "teammates": teammates,
            "team_board": team_board,
            "declarations": declarations,
            "declaration_decisions": declaration_decisions,
            "reconciliation": anomalies,
            "raw_records": verified,
            "indexed_raw": indexed_raw,
        }

    def compare(self, expected: dict[str, Any]) -> dict[str, Any]:
        actual = self.capture(expected["task_id"], expected["record_id"])
        for field in (
            "record_id",
            "sequence",
            "sha256",
            "byte_length",
            "payload",
            "hot_note",
            "hot_note_history",
            "memory_indexes",
            "teammates",
            "team_board",
            "declarations",
            "declaration_decisions",
            "reconciliation",
            "raw_records",
            "indexed_raw",
        ):
            if actual[field] != expected[field]:
                raise RecoveryVerificationError(f"public recovery field differs: {field}")
        return actual


class ConsumerRecoveryProbe:
    """Read durable cursor counts, replay exactly one processed event, compare receipts."""

    def __init__(self, compose_file: Path, project: str) -> None:
        self._compose_file = compose_file
        self._project = project

    def execute(self, sql: str) -> str:
        import subprocess

        env = {**os.environ, "COMPOSE_PROJECT_NAME": self._project}
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(self._compose_file),
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                os.environ.get("POSTGRES_USER", "postgres"),
                "-d",
                "sextans",
                "-Atc",
                sql,
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        return result.stdout.strip()

    def counts(self) -> dict[str, int]:
        result = self.execute("""
            SELECT json_build_object(
                'inbox_processed', (SELECT count(*) FROM session.event_inbox
                    WHERE status='processed'),
                'outbox_published', (SELECT count(*) FROM session.outbox_event
                    WHERE published_at IS NOT NULL),
                'task_outbox_published', (SELECT count(*) FROM session.task_event_outbox
                    WHERE published_at IS NOT NULL),
                'terminal_operations', (SELECT count(*) FROM runtime_checkpoint.mcp_operation
                    WHERE status <> 'pending'),
                'messages', (SELECT count(*) FROM session.message),
                'tool_calls', (SELECT count(*) FROM session.tool_call)
            )::text
        """)
        return json.loads(result)

    def replay_processed_event(self, task_id: str) -> dict[str, Any]:
        before = self.counts()
        event = self.execute(
            "SELECT inbox.event_id FROM session.event_inbox inbox "
            "JOIN session.task_event event ON event.event_id = inbox.event_id "
            "WHERE inbox.status='processed' AND event.task_id = '" + task_id + "' "
            "AND event.event_type = 'memory.index.created' "
            "ORDER BY inbox.processed_at DESC LIMIT 1"
        )
        if not event:
            raise RecoveryVerificationError(
                "no processed inbox event is available for cursor replay"
            )
        # The management command uses the same public consumer transaction and unique
        # receipts as normal delivery. It does not call tools or create a new operation.
        import subprocess

        result = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(self._compose_file),
                "exec",
                "-T",
                "-e",
                f"VERIFY_EVENT_ID={event}",
                "control-plane",
                "python",
                "manage.py",
                "verify_consumer_recovery",
            ],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "COMPOSE_PROJECT_NAME": self._project},
        )
        if result.returncode != 0:
            raise RecoveryVerificationError(
                f"consumer idempotent replay failed: {result.stderr[-2000:]}"
            )
        time.sleep(0.2)
        after = self.counts()
        if after != before:
            raise RecoveryVerificationError(
                f"replaying a processed event changed durable effects: {before} -> {after}"
            )
        return {
            "event_id": event,
            "before": before,
            "after": after,
            "duplicate_external_effects": 0,
        }


class RecoveryVerificationCommand:
    def run(self, argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(
            description="Public API and consumer-cursor recovery acceptance"
        )
        parser.add_argument("--api-url", default=os.environ.get("API_URL", "http://127.0.0.1:8000"))
        parser.add_argument("--username", default=os.environ.get("SMOKE_USERNAME", "admin"))
        parser.add_argument("--password", default=os.environ.get("SMOKE_PASSWORD", "admin1234"))
        parser.add_argument("--task-id", default=os.environ.get("SMOKE_TASK_ID", ""))
        parser.add_argument("--record-id", default="")
        parser.add_argument("--evidence", type=Path)
        parser.add_argument("--compose-file", type=Path)
        parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME", "sextans"))
        parser.add_argument("--verify-report", type=Path, required=True)
        args = parser.parse_args(argv)
        report: dict[str, Any] = {"status": "failed", "static_config_is_not_recovery": True}
        try:
            if not args.task_id:
                raise RecoveryVerificationError("--task-id or SMOKE_TASK_ID is required")
            client = ApiClient(args.api_url, args.username, args.password)
            evidence = PublicRecoveryEvidence(client)
            if args.evidence and args.evidence.is_file():
                report["public_reads"] = evidence.compare(json.loads(args.evidence.read_text()))
            else:
                report["public_reads"] = evidence.capture(args.task_id, args.record_id)
            if args.compose_file:
                report["consumer_recovery"] = ConsumerRecoveryProbe(
                    args.compose_file, args.project
                ).replay_processed_event(args.task_id)
            if os.environ.get("VERIFY_CONTINUED_WORK") == "true":
                try:
                    from backup.delivery_smoke import DeliverySmoke
                except ModuleNotFoundError:  # Direct execution from deploy/backup.
                    from delivery_smoke import DeliverySmoke

                continued = DeliverySmoke(client).run(
                    "恢复后继续工作：完整原始档案、热点笔记、语义索引和协作者任务。",
                    float(os.environ.get("SMOKE_TIMEOUT", "300")),
                )
                report["continued_work"] = continued
                if args.compose_file:
                    report["continued_consumer_recovery"] = ConsumerRecoveryProbe(
                        args.compose_file, args.project
                    ).replay_processed_event(continued["task_id"])
                report["continued_evidence_file"] = os.environ.get("VERIFY_CONTINUED_EVIDENCE", "")
                if report["continued_evidence_file"]:
                    Path(report["continued_evidence_file"]).write_text(
                        json.dumps(continued, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
            report["status"] = "passed"
            return 0
        except Exception as exc:
            report["error"] = str(exc)
            return 1
        finally:
            args.verify_report.parent.mkdir(parents=True, exist_ok=True)
            args.verify_report.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            print(json.dumps(report, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    return RecoveryVerificationCommand().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())

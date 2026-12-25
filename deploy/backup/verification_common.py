from __future__ import annotations

import hashlib
import http.cookiejar
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol


class DurableRecoveryProbe(Protocol):
    def capture_identity(self, task_id: str, confirmations: list[dict[str, Any]]) -> str: ...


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

    def request(
        self, method: str, path: str, payload: Any = None, *, headers: dict[str, str] | None = None
    ) -> Any:
        return self._request_with_retry(method, path, payload, headers or {})

    def _request_with_retry(
        self, method: str, path: str, payload: Any, extra_headers: dict[str, str]
    ) -> Any:
        headers = {"Accept": "application/json", **extra_headers}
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
            # urllib consumes Request data while opening it. Retries need a fresh
            # immutable request, and later calls may attach idempotency headers.
            attempt_request = urllib.request.Request(
                request.full_url,
                data=request.data,
                headers=dict(request.header_items()),
                method=request.get_method(),
            )
            try:
                with self._opener.open(attempt_request, timeout=30) as response:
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
            # urllib consumes Request data while opening it. Retries need a fresh
            # immutable request, and later calls may attach idempotency headers.
            attempt_request = urllib.request.Request(
                request.full_url,
                data=request.data,
                headers=dict(request.header_items()),
                method=request.get_method(),
            )
            try:
                with self._opener.open(attempt_request, timeout=30) as response:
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
                "actor_kind": row.get("actor_kind", ""),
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
            "confirmation_receipts": [
                record["payload"]
                for record in verified.values()
                if record["kind"] == "interrupt.confirmed"
            ],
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
            "confirmation_receipts",
        ):
            expected_value = expected.get(field, [] if field == "confirmation_receipts" else None)
            if field == "raw_records" and expected_value is not None:
                expected_value = {
                    key: {**value, "actor_kind": value.get("actor_kind", "")}
                    for key, value in expected_value.items()
                }
            if actual[field] != expected_value:
                raise RecoveryVerificationError(f"public recovery field differs: {field}")
        return actual

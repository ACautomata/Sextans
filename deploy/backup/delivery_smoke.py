from __future__ import annotations

import time

from backup.verification_common import (
    ApiClient,
    DurableRecoveryProbe,
    PublicRecoveryEvidence,
    RecoveryVerificationError,
)


class DeliverySmoke:
    """Create acceptance data through the same authenticated public API as the UI."""

    def __init__(self, client: ApiClient, durable: DurableRecoveryProbe | None = None) -> None:
        self._client = client
        self._durable = durable

    def _confirm_pending(self, task_id: str, records: list[dict]) -> set[str]:
        resolved = {
            row["payload"]["interrupt_id"]
            for row in records
            if row["kind"] == "interrupt.confirmed"
            and row.get("actor_kind") == "main_assistant"
        }
        confirmed = set()
        for row in records:
            if (
                row["kind"] != "interrupt.requested"
                or row.get("actor_kind") != "main_assistant"
            ):
                continue
            interrupt_id = row["payload"]["interrupt_id"]
            if interrupt_id in resolved:
                continue
            path = f"/api/sessions/{task_id}/interrupts/{interrupt_id}/resume"
            payload = {"action": "confirm", "expected_version": 1}
            # Each gate is a distinct durable decision. Reusing the first key for
            # another gate would falsely look like a replay instead of authorization.
            headers = {"Idempotency-Key": f"issue124-confirmation-{task_id}-{interrupt_id}"}
            response = self._client.request("POST", path, payload, headers=headers)
            repeated = self._client.request("POST", path, payload, headers=headers)
            if response != repeated:
                raise RecoveryVerificationError(
                    f"confirmation replay returned a different receipt: {interrupt_id}"
                )
            confirmed.add(interrupt_id)
        return confirmed

    def run(self, content: str, timeout: float, with_confirmation: bool = False) -> dict:
        title = f"issue-124 恢复验收 {time.time_ns()}"
        created = self._client.request("POST", "/api/sessions", {"title": title})
        task_id = created["session"]["id"]
        if with_confirmation:
            self._client.request(
                "PATCH", f"/api/sessions/{task_id}/review-mode", {"mode": "manual"}
            )
        self._client.request("POST", f"/api/sessions/{task_id}/messages", {"content": content})
        confirmed: set[str] = set()
        deadline = time.monotonic() + timeout
        latest = None
        terminal_signature = None
        missing: list[str] = []
        while time.monotonic() < deadline:
            listed = self._client.request("GET", f"/api/sessions/{task_id}/raw-records")
            records = listed["records"]
            if with_confirmation:
                confirmed.update(self._confirm_pending(task_id, records))
            if records:
                latest = records[-1]
                if (
                    latest["kind"] == "run.completed"
                    and latest.get("actor_kind") == "main_assistant"
                    and latest.get("payload", {}).get("status") == "completed"
                    and listed["status"]["archive"] == "complete"
                    and bool(confirmed) == with_confirmation
                ):
                    signature = (latest["id"], listed["status"]["archive"])
                    if signature != terminal_signature:
                        # Re-list after a short settle interval so late teammate
                        # wakeups or archive completions cannot change the sealed
                        # evidence after this smoke returns it.
                        terminal_signature = signature
                        time.sleep(2)
                        continue
                    evidence = PublicRecoveryEvidence(self._client).capture(task_id)
                    teammates = evidence["teammates"].get("teammates", [])
                    board = evidence["team_board"]
                    missing = [
                        label
                        for label, ready in (
                            ("hot note", bool(evidence["hot_note"].get("note"))),
                            ("memory index", bool(evidence["memory_indexes"].get("indexes"))),
                            (
                                "two completed teammates",
                                len(teammates) >= 2
                                and all(item.get("status") == "completed" for item in teammates),
                            ),
                            ("two board tasks", len(board.get("tasks", [])) >= 2),
                            ("two board messages", len(board.get("messages", [])) >= 2),
                            ("declarations", bool(evidence["declarations"])),
                            ("declaration decisions", bool(evidence["declaration_decisions"])),
                            ("indexed raw", bool(evidence["indexed_raw"])),
                            (
                                "confirmation receipt",
                                not with_confirmation
                                or {
                                    item["interrupt_id"]
                                    for item in evidence["confirmation_receipts"]
                                }
                                == confirmed,
                            ),
                            (
                                "clean reconciliation",
                                not evidence["reconciliation"].get("anomalies"),
                            ),
                        )
                        if not ready
                    ]
                    if not missing:
                        if with_confirmation:
                            if self._durable is None:
                                raise RecoveryVerificationError(
                                    "confirmation smoke requires a durable recovery probe"
                                )
                            evidence["durable_identity_json"] = self._durable.capture_identity(
                                task_id, evidence["confirmation_receipts"]
                            )
                        return evidence
                    terminal_signature = None
                else:
                    terminal_signature = None
            time.sleep(2)
        raise RecoveryVerificationError(
            f"public run did not complete; missing={missing}; latest={latest}"
        )

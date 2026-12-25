from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

try:
    from backup.verify_recovery import (
        ApiClient,
        ConsumerRecoveryProbe,
        PublicRecoveryEvidence,
        RecoveryVerificationError,
    )
except ModuleNotFoundError:  # Direct execution from deploy/backup.
    from verify_recovery import (
        ApiClient,
        ConsumerRecoveryProbe,
        PublicRecoveryEvidence,
        RecoveryVerificationError,
    )


class DeliverySmoke:
    """Create acceptance data through the same authenticated public API as the UI."""

    def __init__(self, client: ApiClient, durable: ConsumerRecoveryProbe | None = None) -> None:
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
                    if signature == terminal_signature:
                        time.sleep(2)
                        continue
                    terminal_signature = signature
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
            time.sleep(2)
        raise RecoveryVerificationError(
            f"public run did not complete; missing={missing}; latest={latest}"
        )


class DeliverySmokeCommand:
    def run(self, argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(description="Real public-API backup/recovery fixture")
        parser.add_argument("--api-url", default=os.environ.get("API_URL", "http://127.0.0.1:8000"))
        parser.add_argument("--username", default=os.environ.get("SMOKE_USERNAME", "admin"))
        parser.add_argument("--password", default=os.environ.get("SMOKE_PASSWORD", "admin1234"))
        parser.add_argument("--timeout", type=float, default=300)
        parser.add_argument("--with-confirmation", action="store_true")
        parser.add_argument("--compose-file", type=Path)
        parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME", "sextans"))
        parser.add_argument("--evidence", type=Path, required=True)
        args = parser.parse_args(argv)
        try:
            if args.with_confirmation and args.compose_file is None:
                raise RecoveryVerificationError("--with-confirmation requires --compose-file")
            durable = (
                ConsumerRecoveryProbe(args.compose_file, args.project)
                if args.compose_file
                else None
            )
            evidence = DeliverySmoke(
                ApiClient(args.api_url, args.username, args.password), durable
            ).run(
                "执行离线交付恢复验收，保留完整原始结果、热点记忆和协作者任务。",
                args.timeout,
                with_confirmation=args.with_confirmation,
            )
            args.evidence.parent.mkdir(parents=True, exist_ok=True)
            args.evidence.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n")
            print(json.dumps({"status": "passed", "task_id": evidence["task_id"]}))
            return 0
        except Exception as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}))
            return 1


def main(argv: list[str] | None = None) -> int:
    return DeliverySmokeCommand().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())

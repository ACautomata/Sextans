from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

try:
    from backup.verify_recovery import (
        ApiClient,
        PublicRecoveryEvidence,
        RecoveryVerificationError,
    )
except ModuleNotFoundError:  # Direct execution from deploy/backup.
    from verify_recovery import ApiClient, PublicRecoveryEvidence, RecoveryVerificationError


class DeliverySmoke:
    """Create acceptance data through the same authenticated public API as the UI."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def run(self, content: str, timeout: float) -> dict:
        title = f"issue-124 恢复验收 {time.time_ns()}"
        created = self._client.request("POST", "/api/sessions", {"title": title})
        task_id = created["session"]["id"]
        self._client.request("POST", f"/api/sessions/{task_id}/messages", {"content": content})
        deadline = time.monotonic() + timeout
        latest = None
        terminal_signature = None
        missing: list[str] = []
        while time.monotonic() < deadline:
            listed = self._client.request("GET", f"/api/sessions/{task_id}/raw-records")
            records = listed["records"]
            if records:
                latest = records[-1]
                if (
                    latest["kind"] == "run.completed"
                    and latest.get("actor_kind") == "main_assistant"
                    and latest.get("payload", {}).get("status") == "completed"
                    and listed["status"]["archive"] == "complete"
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
                                "clean reconciliation",
                                not evidence["reconciliation"].get("anomalies"),
                            ),
                        )
                        if not ready
                    ]
                    if not missing:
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
        parser.add_argument("--evidence", type=Path, required=True)
        args = parser.parse_args(argv)
        try:
            evidence = DeliverySmoke(ApiClient(args.api_url, args.username, args.password)).run(
                "执行离线交付恢复验收，保留完整原始结果、热点记忆和协作者任务。",
                args.timeout,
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

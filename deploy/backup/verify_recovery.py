from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from backup.delivery_smoke import DeliverySmoke
from backup.verification_common import (
    ApiClient,
    PublicRecoveryEvidence,
    RecoveryVerificationError,
)


class ConsumerRecoveryProbe:
    """Read durable cursor counts, replay exactly one processed event, compare receipts."""

    def __init__(self, compose_file: Path, project: str) -> None:
        self._compose_file = compose_file
        self._project = project

    def execute(self, sql: str) -> str:
        env = {**os.environ, "COMPOSE_PROJECT_NAME": self._project}
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self._project,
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
                'tool_calls', (SELECT count(*) FROM session.tool_call),
                'confirmation_receipts', (SELECT count(*) FROM session.review_confirmation
                    WHERE status IN ('decided', 'resolved')),
                'resume_receipts', (SELECT count(*) FROM session.interrupt_resume)
            )::text
        """)
        return json.loads(result)

    def capture_identity(self, task_id: str, confirmations: list[dict[str, Any]]) -> str:
        """Seal database identities needed to exercise the real runtime stores."""
        uuid.UUID(task_id)
        for item in confirmations:
            uuid.UUID(item["confirmation_id"])
        result = self.execute(f"""
            SELECT json_build_object(
                'confirmations', COALESCE((SELECT json_agg(json_build_object(
                    'confirmation_id', id::text,
                    'confirmation_version', version - 1,
                    'resolved_version', version,
                    'decided_by', decided_by::text,
                    'interrupt_id', interrupt_id,
                    'actor_kind', actor_kind,
                    'actor_id', actor_id,
                    'run_id', run_id,
                    'resume_run_id', resume_run_id,
                    'idempotency_key', decision->>'idempotency_key',
                    'tool_call_ids', (SELECT json_agg(review->>'tool_call_id')
                        FROM jsonb_array_elements(reviews) review),
                    'status', status
                ) ORDER BY interrupt_id) FROM session.review_confirmation
                WHERE session_id = '{task_id}'::uuid AND status IN ('decided', 'resolved')), '[]'),
                'operations', COALESCE((SELECT json_agg(json_build_object(
                    'operation_id', operation_id,
                    'tool_call_id', tool_call_id,
                    'tool_name', tool_name,
                    'status', status,
                    'run_id', run_id,
                    'actor_kind', actor_kind,
                    'actor_id', actor_id,
                    'work_id', work_id,
                    'output', output
                ) ORDER BY operation_id) FROM runtime_checkpoint.mcp_operation
                WHERE session_id = '{task_id}'::uuid AND status <> 'pending'
                  AND tool_name <> 'human_confirmation'), '[]'),
                'leases', COALESCE((SELECT json_agg(json_build_object(
                    'operation_id', receipt.operation_id,
                    'receipt_id', receipt.receipt_id
                ) ORDER BY receipt.operation_id)
                FROM runtime_checkpoint.operation_delivery_receipt receipt
                JOIN runtime_checkpoint.mcp_operation operation
                  ON operation.operation_id = receipt.operation_id
                WHERE operation.session_id = '{task_id}'::uuid
                  AND receipt.delivered_at IS NOT NULL), '[]')
            )::text
        """)
        evidence = json.loads(result)
        public_ids = {item["confirmation_id"] for item in confirmations}
        if {item["confirmation_id"] for item in evidence["confirmations"]} != public_ids:
            raise RecoveryVerificationError("public and durable confirmation identities differ")
        if not evidence["operations"]:
            raise RecoveryVerificationError("no completed actor/work operation was sealed")
        if not any(
            item["actor_kind"] == "teammate" and item["work_id"] for item in evidence["operations"]
        ):
            raise RecoveryVerificationError("no teammate work-scoped operation was sealed")
        if not evidence["leases"]:
            raise RecoveryVerificationError("no delivered actor operation lease was sealed")
        return json.dumps(evidence, ensure_ascii=False, sort_keys=True)

    def verify_runtime_identity(self, evidence: dict[str, Any]) -> dict[str, Any]:
        # Docker Desktop only bind-mounts paths under shared locations such as the
        # project tree. A system temp directory is not shared (and may mount as an
        # empty directory), so stage the evidence beside the compose file. The
        # container runs as a non-root uid, hence the explicit read permissions.
        with tempfile.TemporaryDirectory(
            prefix=".restore-verify-", dir=self._compose_file.parent
        ) as directory:
            os.chmod(directory, 0o755)
            evidence_file = Path(directory) / "evidence.json"
            evidence_file.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
            evidence_file.chmod(0o644)
            result = subprocess.run(
                [
                    "docker",
                    "compose",
                    "-p",
                    self._project,
                    "-f",
                    str(self._compose_file),
                    "run",
                    "--pull",
                    "never",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "-v",
                    f"{evidence_file}:/acceptance-evidence.json:ro",
                    "-v",
                    f"{self._compose_file.parent / 'deploy/backup'}:/acceptance:ro",
                    "--entrypoint",
                    "python",
                    "agent-runtime",
                    "/acceptance/runtime_recovery.py",
                    "/acceptance-evidence.json",
                ],
                check=False,
                capture_output=True,
                text=True,
                env={**os.environ, "COMPOSE_PROJECT_NAME": self._project},
            )
        if result.returncode != 0:
            raise RecoveryVerificationError(
                f"runtime identity recovery failed: {result.stderr[-2000:]}"
            )
        return json.loads(result.stdout.strip().splitlines()[-1])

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
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self._project,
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
            sealed = None
            if args.evidence and args.evidence.is_file():
                sealed = json.loads(args.evidence.read_text())
                report["public_reads"] = evidence.compare(sealed)
            else:
                report["public_reads"] = evidence.capture(args.task_id, args.record_id)
            if sealed and sealed.get("durable_identity_json"):
                if not args.compose_file:
                    raise RecoveryVerificationError("runtime verification requires --compose-file")
                durable = ConsumerRecoveryProbe(args.compose_file, args.project)
                report["durable_identity"] = (
                    durable.capture_identity(args.task_id, sealed["confirmation_receipts"])
                    == sealed["durable_identity_json"]
                )
                if not report["durable_identity"]:
                    raise RecoveryVerificationError("durable confirmation identity differs")
                report["runtime_identity"] = durable.verify_runtime_identity(sealed)
            if args.compose_file:
                report["consumer_recovery"] = ConsumerRecoveryProbe(
                    args.compose_file, args.project
                ).replay_processed_event(args.task_id)
            if os.environ.get("VERIFY_CONTINUED_WORK") == "true":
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




class DeliverySmokeCommand:
    """Create sealed acceptance evidence through the same public API as the UI."""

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
    args = list(sys.argv[1:] if argv is None else argv)
    if "--create-smoke" in args:
        args.remove("--create-smoke")
        return DeliverySmokeCommand().run(args)
    return RecoveryVerificationCommand().run(args)


if __name__ == "__main__":
    raise SystemExit(main())

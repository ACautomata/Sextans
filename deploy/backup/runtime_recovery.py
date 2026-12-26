from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime_app.config import Settings
from runtime_app.gate.postgres_idempotency import OperationResumeReceiptStore
from runtime_app.postgres_operations import PostgresOperationStore


class RuntimeRecoveryError(RuntimeError):
    pass


class RuntimeRecoveryProbe:
    """Read restored facts through the runtime's actual durable store adapters."""

    def __init__(self, operations: Any, receipts: Any) -> None:
        self._operations = operations
        self._receipts = receipts

    async def verify(self, evidence: dict[str, Any]) -> dict[str, Any]:
        confirmations = evidence.get("confirmation_receipts") or []
        if not confirmations:
            raise RuntimeRecoveryError("no public confirmation receipt was sealed")
        expected = json.loads(evidence["durable_identity_json"])
        if len(expected["confirmations"]) != len(confirmations):
            raise RuntimeRecoveryError("durable/public confirmation count differs")
        recovered_confirmations = []
        for public in sorted(confirmations, key=lambda item: item["interrupt_id"]):
            row = next(
                (
                    item
                    for item in expected["confirmations"]
                    if item["interrupt_id"] == public["interrupt_id"]
                ),
                None,
            )
            if row is None:
                raise RuntimeRecoveryError("public confirmation is not durably bound")
            expected_receipt = {
                "run_id": row["resume_run_id"],
                "interrupt_id": row["interrupt_id"],
                "actor_id": row["actor_id"],
            }
            receipt = await self._receipts.get_by_interrupt(
                evidence["task_id"], row["interrupt_id"], row["actor_id"]
            )
            actual = (
                None
                if receipt is None
                else {
                    "run_id": receipt.run_id,
                    "interrupt_id": receipt.interrupt_id,
                    "actor_id": receipt.actor_id,
                }
            )
            if actual != expected_receipt:
                raise RuntimeRecoveryError(f"runtime resume receipt differs: {actual}")
            for field in (
                "confirmation_id",
                "confirmation_version",
                "resolved_version",
                "decided_by",
                "actor_kind",
                "actor_id",
                "run_id",
                "resume_run_id",
                "idempotency_key",
                "tool_call_ids",
            ):
                if public.get(field) != row.get(field):
                    raise RuntimeRecoveryError(f"public confirmation identity differs: {field}")
            operation = await self._operations.get_by_tool_call_async(
                f"resume:{evidence['task_id']}:{row['actor_id']}:{row['idempotency_key']}",
                session_id=evidence["task_id"],
                actor_id=row["actor_id"],
            )
            if operation is None or operation.output != expected_receipt:
                raise RuntimeRecoveryError("actor-scoped runtime resume operation differs")
            if row["status"] not in {"decided", "resolved"}:
                raise RuntimeRecoveryError("confirmation has no durable decision receipt")
            recovered_confirmations.append(actual)

        operations = []
        for expected_operation in expected["operations"]:
            operation = await self._operations.get_by_tool_call_async(
                expected_operation["tool_call_id"],
                session_id=evidence["task_id"],
                actor_id=expected_operation["actor_id"],
                work_id=expected_operation["work_id"],
            )
            if operation is None:
                raise RuntimeRecoveryError("actor/work operation was not recovered")
            actual = {
                key: str(getattr(operation, key))
                for key in (
                    "operation_id",
                    "tool_call_id",
                    "tool_name",
                    "status",
                    "run_id",
                    "actor_kind",
                    "actor_id",
                    "work_id",
                )
            }
            actual["output"] = operation.output
            if actual != expected_operation:
                raise RuntimeRecoveryError(f"actor/work operation differs: {actual}")
            if operation.actor_kind == "teammate" and not operation.work_id:
                raise RuntimeRecoveryError("teammate operation has no work identity")
            operations.append(actual)

        leases = []
        for lease in expected["leases"]:
            reclaimed = await self._operations.claim_delivery(
                lease["operation_id"], f"issue124-restore-probe:{lease['operation_id']}"
            )
            if reclaimed:
                raise RuntimeRecoveryError("delivered operation lease allowed duplicate delivery")
            leases.append({"operation_id": lease["operation_id"], "duplicate_delivery": False})
        return {
            "status": "verified",
            "resume_receipts": recovered_confirmations,
            "actor_work_operations": operations,
            "delivered_leases": leases,
            "duplicate_external_effects": 0,
        }


class RuntimeRecoveryCommand:
    """Exercise restored runtime identity through the real durable store adapters."""

    async def run(self, evidence_path: str) -> dict[str, Any]:
        with open(evidence_path, encoding="utf-8") as source:
            evidence = json.load(source)
        pool = AsyncConnectionPool(
            conninfo=Settings.from_env().conninfo("runtime_checkpoint"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await pool.open()
        try:
            operations = PostgresOperationStore(pool)
            return await RuntimeRecoveryProbe(
                operations, OperationResumeReceiptStore(operations)
            ).verify(evidence)
        finally:
            await pool.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify restored runtime identity through real stores"
    )
    parser.add_argument("evidence")
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(RuntimeRecoveryCommand().run(args.evidence))
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(
            json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

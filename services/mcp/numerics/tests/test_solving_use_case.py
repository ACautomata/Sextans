from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from numerics.adapter.solver.pool import WorkerPoolSolverBackend
from numerics.application.solving.model import (
    IdentityClaimError,
    InvalidSolveInput,
    ResourcePolicy,
    RunNotFoundError,
    RunStatus,
    SolveForbidden,
)
from numerics.application.solving.use_case import (
    GetRunResultUseCase,
    SolveModelUseCase,
    SolveRunOptions,
)
from solving_fakes import InMemoryRunRepository, ScriptedSolverBackend


class SolveUseCaseFixtureFactory:
    def claims(self, role: str = "member", **overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "session_id": str(uuid4()),
            "role": role,
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        base.update(overrides)
        return base

    def use_cases(
        self,
        succeed_after_polls: int | None = None,
        succeed_delay_seconds: float | None = None,
        policy: ResourcePolicy | None = None,
        fail_kind: str | None = None,
    ) -> tuple[
        InMemoryRunRepository,
        ScriptedSolverBackend,
        SolveModelUseCase,
        GetRunResultUseCase,
    ]:
        repo = InMemoryRunRepository()
        backend = ScriptedSolverBackend(
            repo,
            succeed_after_polls=succeed_after_polls,
            succeed_delay_seconds=succeed_delay_seconds,
            fail_kind=fail_kind,
        )
        options = SolveRunOptions(
            poll_interval_seconds=0.02,
            image_digest="sha256:test-image",
            environment_lock_hash="lock-test",
        )
        solve = SolveModelUseCase(
            repo, backend, policy or ResourcePolicy(), options
        )
        result = GetRunResultUseCase(repo)
        return repo, backend, solve, result


factory = SolveUseCaseFixtureFactory()


class TestSolveModelUseCase:
    async def test_foreground_success_returns_complete_data_without_delivery(self) -> None:
        repo, backend, solve, _ = factory.use_cases(succeed_after_polls=2)
        claims = factory.claims()
        data = await solve.execute(
            claims,
            code="import json\nprint(1)\n",
            params={"n": 4},
            timeout=5,
            operation_id="op-fg-1",
            tool_call_id="tc-1",
        )
        assert data["ok"] is True
        assert "pending" not in data
        assert data["run_status"] == "succeeded"
        assert data["mcp_server"] == "numerics"
        assert data["tool_name"] == "solve_model"
        assert data["result_kind"] == "solver"
        assert data["operation_id"] == "op-fg-1"
        assert data["tool_call_id"] == "tc-1"
        assert data["params"] == {"n": 4}
        assert data["metrics"] == {"root": 2.0}
        assert data["resources"]["walltime_seconds"] == 600
        assert data["solver_backend"] == "worker_pool"
        assert data["image_digest"] == "sha256:test-image"
        assert data["environment_lock_hash"] == "lock-test"
        assert isinstance(data["duration_ms"], int)
        assert isinstance(data["code_sha256"], str) and len(data["code_sha256"]) == 64
        assert len(backend.submitted_specs) == 1
        row = await repo.get_by_id(data["run_id"])
        assert row is not None and row.detached is False
        assert row.completion_event_id is None

    async def test_domain_failure_returns_ok_true_with_failed_status(self) -> None:
        _, backend, solve, _ = factory.use_cases(fail_kind="non_zero_exit")
        data = await solve.execute(
            factory.claims(), code="raise SystemExit(3)", timeout=5, operation_id="op-f"
        )
        assert data["ok"] is True
        assert data["run_status"] == "failed"
        assert data["metrics"] is None
        assert data["error_kind"] == "non_zero_exit"
        assert "pending" not in data

    async def test_run_in_background_returns_pending_immediately(self) -> None:
        repo, backend, solve, _ = factory.use_cases(succeed_delay_seconds=10.0)
        started = datetime.now(UTC)
        data = await solve.execute(
            factory.claims(),
            code="import time; time.sleep(5)",
            timeout=60,
            run_in_background=True,
            operation_id="op-bg-1",
            tool_call_id="tc-bg",
        )
        elapsed = (datetime.now(UTC) - started).total_seconds()
        assert elapsed < 1.0
        assert data == {
            "ok": True,
            "pending": True,
            "operation_id": "op-bg-1",
            "run_id": data["run_id"],
            "run_status": "running",
            "mcp_server": "numerics",
            "tool_name": "solve_model",
            "tool_call_id": "tc-bg",
        }
        row = await repo.get_by_id(data["run_id"])
        assert row is not None and row.detached is True
        assert backend.cancelled_jobs == []

    async def test_short_timeout_detaches_and_delivery_registered_later(self) -> None:
        repo, backend, solve, _ = factory.use_cases(succeed_delay_seconds=2.0)
        data = await solve.execute(
            factory.claims(),
            code="import time; time.sleep(2)",
            timeout=1,
            operation_id="op-detach",
        )
        assert data["pending"] is True and data["run_status"] == "running"
        assert backend.cancelled_jobs == []
        row = await repo.get_by_id(data["run_id"])
        assert row is not None and row.detached is True
        assert row.completion_event_id is None

        snapshot = await backend.get_job(row.id)
        for _ in range(150):
            if snapshot.run_status == RunStatus.SUCCEEDED:
                break
            await asyncio.sleep(0.05)
            snapshot = await backend.get_job(row.id)
        saved = await repo.save_snapshot(row.id, snapshot)
        assert saved is not None and saved.run_status == RunStatus.SUCCEEDED
        assert saved.completion_event_id is not None
        assert saved.next_delivery_at is not None
        assert backend.cancelled_jobs == []

    async def test_idempotent_reuse_and_conflict(self) -> None:
        _, backend, solve, _ = factory.use_cases(succeed_delay_seconds=30.0)
        claims = factory.claims()
        first = await solve.execute(
            claims,
            code="x=1",
            params={"a": 1},
            run_in_background=True,
            operation_id="op-idem-u",
        )
        second = await solve.execute(
            claims,
            code="x=1",
            params={"a": 1},
            run_in_background=True,
            operation_id="op-idem-u",
        )
        assert first["run_id"] == second["run_id"]
        assert len(backend.submitted_specs) == 1

        with pytest.raises(InvalidSolveInput) as excinfo:
            await solve.execute(
                claims,
                code="x=2",
                params={"a": 1},
                run_in_background=True,
                operation_id="op-idem-u",
            )
        assert excinfo.value.category == "idempotency_conflict"
        assert len(backend.submitted_specs) == 1
        assert backend.cancelled_jobs == []

    async def test_admission_rules_reject_invalid_and_viewer(self) -> None:
        _, _, solve, _ = factory.use_cases()
        claims = factory.claims()
        with pytest.raises(SolveForbidden):
            await solve.execute(factory.claims(role="viewer"), code="x=1")
        with pytest.raises(IdentityClaimError):
            await solve.execute(factory.claims(session_id=""), code="x=1")
        for bad_timeout in (0, 121, True, 1.5):
            with pytest.raises(InvalidSolveInput):
                await solve.execute(claims, code="x=1", timeout=bad_timeout)
        with pytest.raises(InvalidSolveInput) as cap:
            await solve.execute(claims, code="x=1", resources={"cpus": 999})
        assert cap.value.category == "resource_exceeds_pool_capacity"
        assert cap.value.details["category"] == "resource_exceeds_pool_capacity"
        with pytest.raises(InvalidSolveInput) as mem_cap:
            await solve.execute(claims, code="x=1", resources={"memory_mb": 999999})
        assert mem_cap.value.category == "resource_exceeds_pool_capacity"
        with pytest.raises(InvalidSolveInput):
            await solve.execute(claims, code="x=1", params={"bad": float("nan")})
        with pytest.raises(InvalidSolveInput):
            await solve.execute(claims, code="x=1", params={"bad": None})

    async def test_infrastructure_failure_from_backend_propagates(self) -> None:
        _, backend, solve, _ = factory.use_cases()
        backend.fail_submit_with = ConnectionError("pool database down")
        with pytest.raises(ConnectionError):
            await solve.execute(factory.claims(), code="x=1", operation_id="op-infra")

    async def test_pool_backend_is_single_write_owner_of_submission_row(self) -> None:
        repo = InMemoryRunRepository()
        insert_calls: list[str] = []
        original_insert = repo.insert_idempotent

        async def counting_insert(candidate):
            insert_calls.append(candidate.operation_id)
            return await original_insert(candidate)

        repo.insert_idempotent = counting_insert  # type: ignore[method-assign]
        backend = WorkerPoolSolverBackend(repo)
        solve = SolveModelUseCase(
            repo,
            backend,
            ResourcePolicy(),
            options=SolveRunOptions(poll_interval_seconds=0.01),
        )
        claims = factory.claims()
        first = await solve.execute(
            claims, code="x=1", run_in_background=True, operation_id="op-single-owner"
        )
        assert first["pending"] is True
        assert insert_calls == ["op-single-owner"]

        second = await solve.execute(
            claims, code="x=1", run_in_background=True, operation_id="op-single-owner"
        )
        assert second["run_id"] == first["run_id"]
        assert insert_calls == ["op-single-owner"]

        with pytest.raises(InvalidSolveInput) as conflict:
            await solve.execute(
                claims, code="x=2", run_in_background=True, operation_id="op-single-owner"
            )
        assert conflict.value.category == "idempotency_conflict"
        assert conflict.value.code == "INVALID_INPUT"
        assert conflict.value.details["category"] == "idempotency_conflict"
        assert insert_calls == ["op-single-owner"]

        source_path = (
            Path(__file__).resolve().parents[1]
            / "src/numerics/application/solving/use_case.py"
        )
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id != "NumericalRun"
                if isinstance(node.func, ast.Attribute):
                    assert node.func.attr != "insert_idempotent"


class TestGetRunResultUseCase:
    async def test_scoped_lookup_and_not_found(self) -> None:
        _, _, solve, get_result = factory.use_cases(succeed_after_polls=1)
        claims = factory.claims()
        pending = await solve.execute(
            claims, code="x=1", run_in_background=True, operation_id="op-get-1"
        )
        run_id = pending["run_id"]
        view = await get_result.execute(claims, run_id=run_id)
        assert view["run_id"] == run_id
        assert view["ok"] is True
        assert "pending" not in view

        with pytest.raises(RunNotFoundError):
            await get_result.execute(factory.claims(), run_id=run_id)
        with pytest.raises(RunNotFoundError):
            await get_result.execute(
                factory.claims(session_id=str(uuid4())), run_id=run_id
            )
        with pytest.raises(RunNotFoundError):
            await get_result.execute(
                factory.claims(tenant_id=str(uuid4())), run_id=run_id
            )
        with pytest.raises(RunNotFoundError):
            await get_result.execute(claims, run_id=str(uuid4()))
        with pytest.raises(IdentityClaimError):
            await get_result.execute(factory.claims(session_id=""), run_id=run_id)

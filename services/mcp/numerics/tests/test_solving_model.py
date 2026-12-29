from __future__ import annotations

import hashlib
import inspect
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from numerics.application.solving.model import (
    EffectiveResources,
    IdentityClaimError,
    InvalidSolveInput,
    JobSnapshot,
    NumericalRun,
    ResourcePolicy,
    RunOutcome,
    RunStatus,
    SolveForbidden,
    SolveIdentity,
    StreamCapture,
    canonical_codec,
)


class TestSolveIdentity:
    def test_claims_bind_identity_and_require_session(self) -> None:
        tenant_id = str(uuid4())
        user_id = str(uuid4())
        session_id = str(uuid4())
        identity = SolveIdentity.from_claims(
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "session_id": session_id,
                "role": "member",
                "actor_kind": "teammate",
                "actor_id": "teammate:abc",
            }
        )
        assert identity.tenant_id == tenant_id
        assert identity.user_id == user_id
        assert identity.session_id == session_id
        assert identity.role == "member"
        assert identity.actor_kind == "teammate"
        assert identity.actor_id == "teammate:abc"
        identity.authorize_solve()

    @pytest.mark.parametrize("missing", ["tenant_id", "user_id", "session_id"])
    def test_missing_identity_claims_rejected(self, missing: str) -> None:
        claims = {
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "session_id": str(uuid4()),
        }
        claims[missing] = ""
        with pytest.raises(IdentityClaimError):
            SolveIdentity.from_claims(claims)
        del claims[missing]
        with pytest.raises(IdentityClaimError):
            SolveIdentity.from_claims(claims)

    def test_viewer_cannot_submit_but_identity_is_claim_bound(self) -> None:
        identity = SolveIdentity.from_claims(
            {
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "session_id": str(uuid4()),
                "role": "viewer",
            }
        )
        with pytest.raises(SolveForbidden):
            identity.authorize_solve()


class TestResourcePolicy:
    def test_defaults_and_effective_resources(self) -> None:
        policy = ResourcePolicy(
            max_walltime_seconds=600, max_cpus=2.0, max_memory_mb=2048
        )
        request = policy.validate_request("import numpy", None, None, 60, False)
        assert request.params == {}
        assert request.effective_resources.cpus == 1.0
        assert request.effective_resources.memory_mb == 1024
        assert request.effective_resources.walltime_seconds == 600
        assert request.effective_resources.queue is None

    @pytest.mark.parametrize("timeout", [0, 121, -1, True, 1.5, "10"])
    def test_timeout_bounds_and_types_rejected(self, timeout) -> None:
        policy = ResourcePolicy()
        with pytest.raises(InvalidSolveInput) as info:
            policy.validate_request("x = 1", {}, None, timeout, False)
        assert info.value.code == "INVALID_INPUT"
        assert info.value.category == "invalid_timeout"

    @pytest.mark.parametrize("code", ["", "   ", "x" * 100001, 123, None])
    def test_code_constraints(self, code) -> None:
        policy = ResourcePolicy()
        with pytest.raises(InvalidSolveInput) as info:
            policy.validate_request(code, {}, None, 60, False)
        assert info.value.code == "INVALID_INPUT"

    @pytest.mark.parametrize(
        "params",
        [
            {"x": float("nan")},
            {"x": float("inf")},
            {"nested": [{"y": float("-inf")}]},
            ["not", "dict"],
        ],
    )
    def test_non_finite_or_non_dict_params_rejected(self, params) -> None:
        policy = ResourcePolicy()
        with pytest.raises(InvalidSolveInput) as info:
            policy.validate_request("x = 1", params, None, 60, False)
        assert info.value.code == "INVALID_INPUT"

    def test_walltime_over_server_cap_and_pool_capacity(self) -> None:
        policy = ResourcePolicy(
            max_walltime_seconds=300, max_cpus=2.0, max_memory_mb=1024
        )
        with pytest.raises(InvalidSolveInput) as info:
            policy.validate_request(
                "x=1", {}, {"walltime_seconds": 301}, 60, False
            )
        assert info.value.code == "INVALID_INPUT"
        assert info.value.category == "walltime_exceeds_limit"

        for bad in ({"cpus": 3.0}, {"memory_mb": 2048}):
            with pytest.raises(InvalidSolveInput) as cap_info:
                policy.validate_request("x=1", {}, bad, 60, False)
            assert cap_info.value.code == "INVALID_INPUT"
            assert cap_info.value.category == "resource_exceeds_pool_capacity"
            assert cap_info.value.details["category"] == "resource_exceeds_pool_capacity"

    @pytest.mark.parametrize(
        "resources",
        [
            {"cpus": 0},
            {"cpus": -1},
            {"cpus": True},
            {"memory_mb": 0},
            {"memory_mb": 1.5},
            {"memory_mb": True},
            {"walltime_seconds": 0},
            {"walltime_seconds": 1.5},
            {"queue": 123},
            {"unknown": 1},
            "cpus=1",
        ],
    )
    def test_invalid_resource_shapes_rejected(self, resources) -> None:
        policy = ResourcePolicy()
        with pytest.raises(InvalidSolveInput):
            policy.validate_request("x=1", {}, resources, 60, False)

    def test_hashes_are_canonical_and_distinguish_code_params_resources(self) -> None:
        policy = ResourcePolicy()
        first = policy.validate_request(
            "print(1)", {"b": 2, "a": 1}, {"cpus": 1, "walltime_seconds": 600}, 60, False
        )
        second = policy.validate_request(
            "print(1)", {"a": 1, "b": 2}, None, 60, False
        )
        different_code = policy.validate_request("print(2)", {"a": 1, "b": 2}, None, 60, False)
        assert first.request_hash() == second.request_hash()
        assert first.params_sha256() == second.params_sha256()
        assert first.code_sha256() == hashlib.sha256(
            canonical_codec.encode("print(1)").encode("utf-8")
        ).hexdigest()
        assert first.params_sha256() == hashlib.sha256(
            canonical_codec.encode({"a": 1, "b": 2}).encode("utf-8")
        ).hexdigest()
        assert first.request_hash() != different_code.request_hash()
        assert first.effective_resources.walltime_seconds == 600


class TestNumericalRunDomainModel:
    def make_run(self, detached: bool = False) -> NumericalRun:
        now = datetime.now(UTC)
        return NumericalRun(
            id=str(uuid4()),
            operation_id="op-1",
            tenant_id=str(uuid4()),
            session_id=str(uuid4()),
            user_id=str(uuid4()),
            actor_kind="main_assistant",
            actor_id="main",
            tool_call_id="tc-1",
            code="x = 1",
            code_sha256="a" * 64,
            params={"x": 1},
            params_sha256="b" * 64,
            request_hash="c" * 64,
            requested_resources={},
            resources=EffectiveResources(cpus=1.0, memory_mb=1024, walltime_seconds=600),
            walltime_seconds=600,
            detached=detached,
            image_digest="sha256:img",
            environment_lock_hash="d" * 64,
            created_at=now,
            updated_at=now,
        )

    def test_transitions_live_on_run_with_value_objects(self) -> None:
        signature = inspect.signature(NumericalRun.complete)
        assert len(signature.parameters) <= 4
        run = self.make_run(detached=False)
        now = datetime.now(UTC)
        assert not run.is_terminal()
        run = run.mark_running("worker-1", "lease-1", now + timedelta(seconds=30), now)
        assert run.run_status == RunStatus.RUNNING
        assert run.lease.worker_id == "worker-1"
        assert run.lease_active(now)

        run = run.complete(
            RunStatus.SUCCEEDED,
            RunOutcome(
                exit_code=0,
                result={"metrics": {"root": 2.0}, "ok": True},
                metrics={"root": 2.0},
                streams=StreamCapture(stdout="done\n"),
                started_at=now,
            ),
            now + timedelta(milliseconds=25),
        )
        assert run.is_terminal()
        assert run.outcome.metrics == {"root": 2.0}
        assert run.outcome.streams.stdout == "done\n"
        assert run.lease.lease_expires_at is None
        data = run.terminal_data()
        assert data["ok"] is True
        assert "pending" not in data
        assert data["run_status"] == "succeeded"
        assert data["metrics"] == {"root": 2.0}
        assert data["duration_ms"] == 25
        assert run.completion_event_id is None
        assert run.next_delivery_at is None

    def test_idempotency_invariant_is_owned_by_run_model(self) -> None:
        run = self.make_run()
        run.ensure_request_matches("c" * 64)
        with pytest.raises(InvalidSolveInput) as info:
            run.ensure_request_matches("f" * 64)
        assert info.value.code == "INVALID_INPUT"
        assert info.value.category == "idempotency_conflict"
        assert info.value.details == {
            "category": "idempotency_conflict",
            "operation_id": "op-1",
        }
        assert "operation_id" in info.value.message or "不同" in info.value.message

    def test_complete_rejects_non_terminal_status(self) -> None:
        run = self.make_run()
        with pytest.raises(ValueError, match="terminal"):
            run.complete(RunStatus.RUNNING, RunOutcome(), datetime.now(UTC))

    def test_inline_result_truncation_keeps_metrics_and_full_result_hash(self) -> None:
        run = self.make_run(detached=False)
        now = datetime.now(UTC)
        run = run.mark_running("worker-1", "lease-1", now + timedelta(seconds=30), now)
        large_result = {"curve": [round(i * 0.125, 6) for i in range(200)]}
        full_metrics = {"peak": 99.5, "samples": 200}
        run = run.complete(
            RunStatus.SUCCEEDED,
            RunOutcome(result=large_result, metrics=full_metrics, started_at=now),
            now + timedelta(milliseconds=40),
        )
        data = run.terminal_data(inline_result_max_bytes=64)
        assert data["result"] is None
        assert data["result_truncated"] is True
        assert data["metrics"] == full_metrics
        assert data["result_sha256"] == hashlib.sha256(
            canonical_codec.encode(large_result).encode("utf-8")
        ).hexdigest()

    def test_detached_terminal_registers_fixed_delivery_event_once(self) -> None:
        run = self.make_run(detached=True)
        now = datetime.now(UTC)
        run = run.mark_running("worker-1", "lease-1", now + timedelta(seconds=30), now)
        run = run.complete(
            RunStatus.FAILED,
            RunOutcome(
                exit_code=3,
                error_kind="non_zero_exit",
                error_message="脚本退出码非零",
                started_at=now,
            ),
            now + timedelta(seconds=1),
        )
        assert run.run_status == RunStatus.FAILED
        assert run.completion_event_id is not None
        first_event = run.completion_event_id
        assert run.next_delivery_at is not None
        run = run.mark_lost(now + timedelta(seconds=5))
        assert run.run_status == RunStatus.FAILED
        assert run.outcome.error_kind == "non_zero_exit"
        assert run.lease.lease_id is None
        assert run.completion_event_id == first_event
        assert run.terminal_data()["metrics"] is None
        assert run.pending_data()["pending"] is True

    def test_mark_lost_only_fails_non_terminal_and_never_lies_success(self) -> None:
        run = self.make_run(detached=True)
        now = datetime.now(UTC)
        run = run.mark_running("worker-1", "lease-1", now + timedelta(seconds=10), now)
        run = run.mark_lost(now + timedelta(seconds=11))
        assert run.run_status == RunStatus.FAILED
        assert run.outcome.error_kind == "worker_lost"
        assert run.completion_event_id is not None

        run = run.complete(
            RunStatus.SUCCEEDED,
            RunOutcome(result={"metrics": {"x": 1.0}}, metrics={"x": 1.0}, started_at=now),
            now + timedelta(seconds=12),
        )
        assert run.run_status == RunStatus.FAILED

    def test_apply_snapshot_from_backend_preserves_monotonic_state(self) -> None:
        run = self.make_run(detached=True)
        now = datetime.now(UTC)
        running = run.apply_snapshot(
            JobSnapshot(
                job_id=run.id,
                run_id=run.id,
                run_status=RunStatus.RUNNING,
                worker_id="worker-9",
                started_at=now,
            ),
            now,
        )
        assert running.run_status == RunStatus.RUNNING
        assert running.lease.worker_id == "worker-9"
        queued_again = running.apply_snapshot(
            JobSnapshot(job_id=run.id, run_id=run.id, run_status=RunStatus.QUEUED), now
        )
        assert queued_again.run_status == RunStatus.RUNNING

        snapshot = JobSnapshot(
            job_id=run.id,
            run_id=run.id,
            run_status=RunStatus.SUCCEEDED,
            exit_code=0,
            result={"metrics": {"eig": 1.25}},
            metrics={"eig": 1.25},
            result_sha256="e" * 64,
            stdout="ok",
            started_at=now,
            finished_at=now + timedelta(milliseconds=40),
            duration_ms=40,
        )
        updated = running.apply_snapshot(snapshot, now + timedelta(milliseconds=40))
        assert updated is not running
        assert updated.run_status == RunStatus.SUCCEEDED
        assert updated.outcome.metrics == {"eig": 1.25}
        assert updated.to_job_snapshot().stdout == "ok"
        assert updated.completion_event_id is not None

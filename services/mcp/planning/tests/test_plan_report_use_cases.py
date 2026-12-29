from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
from planning.application.reporting.model import (
    PlanningActor,
    PlanningForbiddenError,
    PlanningIdentityError,
    PlanningInputError,
    PlanVerificationContext,
    PlanVerificationPolicy,
    ReportPayloadPrecheck,
    ReportPublicationBuilder,
    ReportPublicationRecord,
    ReportSubmissionRecord,
    RunLogRecord,
    SearchCriteria,
    SearchPage,
)
from planning.application.reporting.repository import (
    ReportTransaction,
)
from planning.application.reporting.use_case import (
    GetValidationReport,
    SearchExperimentPlanningReports,
    SubmitExperimentPlanningReport,
    ValidateExperimentPlanningReport,
)
from planning.server import PlanningToolbox
from sextans.contracts import (
    ArtifactCard,
    MCPErrorEnvelope,
    SubmitExperimentPlanningReportOutput,
    ValidateExperimentPlanningReportOutput,
    ValidationReport,
)

FORBIDDEN_TOKENS = ("MCP", "numerics", "planning", "sandbox-bash", "solve_model", "Bash")


class SampleData:
    def report(self, **overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "goal": "优化催化反应温度并提高目标产物收率",
            "model_rationale": "基于当前会话正式求解结果选择热力学稳定区间。",
            "parameters": {"temp_k": 300.0},
            "quoted_metrics": [
                {
                    "name": "目标产物收率",
                    "metric_key": "yield_rate",
                    "value": 1.25,
                    "unit": "1",
                    "run_id": "run-1",
                    "tool_call_id": "tc-solve-1",
                }
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-solve-1",
                    "run_id": "run-1",
                    "purpose": "提供目标产物收率实测值",
                }
            ],
            "objective_constraints": [
                {
                    "name": "收率下限",
                    "metric_key": "yield_rate",
                    "target": 1.2,
                    "tolerance": 0.1,
                }
            ],
        }
        base.update(overrides)
        return base

    def row(
        self,
        tenant_id: str,
        session_id: str,
        *,
        tool_call_id: str = "tc-solve-1",
        run_id: str = "run-1",
        tool_name: str = "solve_model",
        mcp_server: str = "numerics",
        status: str = "success",
        review_result: str | None = "allow",
        input_json: dict[str, Any] | None = None,
        output_json: dict[str, Any] | None = None,
    ) -> RunLogRecord:
        return RunLogRecord(
            tool_call_id=tool_call_id,
            tenant_id=tenant_id,
            session_id=session_id,
            tool_name=tool_name,
            mcp_server=mcp_server,
            status=status,
            review_result=review_result,
            input={"params": {"temp_k": 300.0}} if input_json is None else input_json,
            output=(
                {"run_id": run_id, "run_status": "succeeded", "metrics": {"yield_rate": 1.25}}
                if output_json is None
                else output_json
            ),
            created_at="2026-12-29T00:00:00+00:00",
        )

    def assert_clean_reason(self, reason: str) -> None:
        assert reason.strip()
        assert not any(token in reason for token in FORBIDDEN_TOKENS)

    def actor(
        self, tenant_id: str, session_id: str | None, role: str = "researcher"
    ) -> PlanningActor:
        return PlanningActor(
            tenant_id=tenant_id,
            user_id=str(uuid4()),
            session_id=session_id,
            role=role,
        )


_sample = SampleData()


class FakeRunLogRepository:
    def __init__(self, rows: list[RunLogRecord] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, list[str]]] = []
        self.error: Exception | None = None

    async def find_by_tool_call_ids(
        self, tenant_id: str, tool_call_ids: Sequence[str]
    ) -> list[RunLogRecord]:
        self.calls.append((tenant_id, list(tool_call_ids)))
        if self.error is not None:
            raise self.error
        wanted = set(tool_call_ids)
        return [r for r in self.rows if r.tenant_id == tenant_id and r.tool_call_id in wanted]


class FakeReportTransaction:
    def __init__(self, store: FakeReportStore) -> None:
        self._store = store

    async def find_submission_by_operation(
        self, tenant_id: str, operation_id: str | None
    ) -> ReportSubmissionRecord | None:
        if operation_id is None:
            return None
        for item in self._store.submissions:
            if (
                item.tenant_id == tenant_id
                and item.operation_id == operation_id
                and item.submission_kind == "submit"
            ):
                return item
        return None

    async def find_publication_by_submission(
        self, submission_id: str
    ) -> ReportPublicationRecord | None:
        for item in self._store.publications:
            if item.submission_id == submission_id:
                return item
        return None

    async def insert_submission(self, submission: ReportSubmissionRecord) -> None:
        self._store.submissions.append(submission)

    async def insert_publication(self, publication: ReportPublicationRecord) -> None:
        self._store.publications.append(publication)


class FakeReportStore:
    def __init__(self) -> None:
        self.submissions: list[ReportSubmissionRecord] = []
        self.publications: list[ReportPublicationRecord] = []
        self.lock_keys: list[str] = []
        self.searches: list[tuple[str, SearchCriteria]] = []

    @asynccontextmanager
    async def transaction(self, tenant_id: str, lock_key: str) -> AsyncIterator[ReportTransaction]:
        self.lock_keys.append(lock_key)
        yield FakeReportTransaction(self)

    async def find_publication_by_validation(
        self, tenant_id: str, validation_id: str
    ) -> ReportPublicationRecord | None:
        for item in self.publications:
            if item.tenant_id == tenant_id and item.validation_id == validation_id:
                return item
        return None

    async def search_publications(self, tenant_id: str, criteria: SearchCriteria) -> SearchPage:
        self.searches.append((tenant_id, criteria))
        return SearchPage(items=[], total=0)


class UseCaseHarness:
    def __init__(self) -> None:
        self.tenant_id = str(uuid4())
        self.session_id = str(uuid4())
        self.runs = FakeRunLogRepository()
        self.store = FakeReportStore()
        self.submit = SubmitExperimentPlanningReport(self.runs, self.store)
        self.validate = ValidateExperimentPlanningReport(self.runs, self.store)
        self.search = SearchExperimentPlanningReports(self.store)
        self.get_report = GetValidationReport(self.store)


class TestSubmitUseCase:
    async def test_passing_submit_persists_submission_and_bound_publication(self) -> None:
        h = UseCaseHarness()
        h.runs.rows = [_sample.row(h.tenant_id, h.session_id)]

        out = await h.submit.execute(
            _sample.actor(h.tenant_id, h.session_id),
            _sample.report(),
            operation_id="op-1",
            tool_call_id="tc-call-submit",
        )
        assert isinstance(out, SubmitExperimentPlanningReportOutput)
        assert out.ok is True and out.published is True
        assert out.validation.status.value == "passed"
        assert out.report_id is not None
        card = out.artifact_card
        assert card is not None
        assert str(card.artifact_id) == out.report_id
        assert card.artifact_type.value == "experiment_planning_report"
        assert card.validation is not None
        assert card.validation.artifact_id == out.report_id
        assert card.validation.validation_id == out.validation.validation_id
        assert card.validation.binds_payload(card.payload)
        assert card.validation_state.value == "verified"
        ValidationReport.model_validate(card.validation.model_dump(mode="json"))
        _sample.assert_clean_reason(out.reason)

        assert len(h.store.submissions) == 1
        sub = h.store.submissions[0]
        assert sub.submission_kind == "submit"
        assert sub.operation_id == "op-1"
        assert sub.tool_call_id == "tc-call-submit"
        assert sub.report_id == out.report_id
        assert sub.passed is True
        assert sub.validation == out.validation.model_dump(mode="json")
        assert sub.input_hash == out.validation.input_hash
        assert sub.evidence_hash.startswith("sha256:")
        assert sub.evidence_snapshot[0]["tool_call_id"] == "tc-solve-1"
        assert sub.evidence_snapshot[0]["run_id"] == "run-1"

        assert len(h.store.publications) == 1
        pub = h.store.publications[0]
        assert pub.artifact_id == out.report_id
        assert pub.report_id == out.report_id
        assert pub.submission_id == sub.submission_id
        assert pub.card == card.model_dump(mode="json")
        assert pub.validation_id == card.validation.validation_id
        assert h.store.lock_keys == [f"{h.tenant_id}:op-1"]

    async def test_pass_with_warnings_publishes_card(self) -> None:
        h = UseCaseHarness()
        h.runs.rows = [_sample.row(h.tenant_id, h.session_id)]
        report = _sample.report(objective_constraints=[])

        out = await h.submit.execute(
            _sample.actor(h.tenant_id, h.session_id), report, operation_id="op-warn"
        )
        assert out.published is True
        assert out.validation.status.value == "passed_with_warnings"
        assert any(w.code == "no_objective_constraints_declared" for w in out.validation.warnings)
        assert out.artifact_card is not None
        assert len(h.store.publications) == 1

    async def test_failed_and_indeterminate_submit_audit_without_publication(self) -> None:
        h = UseCaseHarness()
        h.runs.rows = [
            _sample.row(h.tenant_id, h.session_id, tool_name="Bash", mcp_server="sandbox-bash")
        ]
        failed = await h.submit.execute(
            _sample.actor(h.tenant_id, h.session_id), _sample.report(), operation_id="op-fail"
        )
        assert failed.ok is True and failed.published is False
        assert failed.report_id is None and failed.artifact_card is None
        assert failed.validation.status.value == "failed"
        assert failed.validation.passed is False
        _sample.assert_clean_reason(failed.reason)

        h2 = UseCaseHarness()
        indeterminate = await h2.submit.execute(
            _sample.actor(h2.tenant_id, h2.session_id), _sample.report(), operation_id="op-ind"
        )
        assert indeterminate.published is False
        assert indeterminate.report_id is None and indeterminate.artifact_card is None
        assert indeterminate.validation.status.value == "indeterminate"
        _sample.assert_clean_reason(indeterminate.reason)

        assert len(h.store.submissions) == 1
        assert h.store.submissions[0].validation_status == "failed"
        assert h.store.submissions[0].report_id is None
        assert h.store.publications == []
        assert len(h2.store.submissions) == 1
        assert h2.store.submissions[0].validation_status == "indeterminate"
        assert h2.store.publications == []

    async def test_viewer_forbidden_before_any_repository_call(self) -> None:
        h = UseCaseHarness()
        with pytest.raises(PlanningForbiddenError):
            await h.submit.execute(
                _sample.actor(h.tenant_id, h.session_id, role="viewer"), _sample.report()
            )
        assert h.runs.calls == []
        assert h.store.submissions == []
        assert h.store.publications == []
        assert h.store.lock_keys == []

    async def test_missing_session_or_invalid_payload_rejected_without_writes(self) -> None:
        h = UseCaseHarness()
        with pytest.raises(PlanningIdentityError):
            await h.submit.execute(
                _sample.actor(h.tenant_id, None), _sample.report(), operation_id="op-x"
            )
        for bad in (
            _sample.report(template_id="wet-lab-1"),
            _sample.report(parameters={"temp_k": float("nan")}),
            _sample.report(parameters={"temp_k": True}),
            _sample.report(run_refs=[]),
            _sample.report(goal="  "),
        ):
            with pytest.raises(PlanningInputError):
                await h.submit.execute(
                    _sample.actor(h.tenant_id, h.session_id), bad, operation_id="op-bad"
                )
        assert h.runs.calls == []
        assert h.store.submissions == []
        assert h.store.publications == []

    async def test_idempotent_replay_returns_first_result_even_after_evidence_changes(self) -> None:
        h = UseCaseHarness()
        h.runs.rows = [
            _sample.row(h.tenant_id, h.session_id, tool_name="Bash", mcp_server="sandbox-bash")
        ]
        actor = _sample.actor(h.tenant_id, h.session_id)
        first = await h.submit.execute(actor, _sample.report(), operation_id="op-same")
        assert first.published is False

        h.runs.rows = [_sample.row(h.tenant_id, h.session_id)]
        second = await h.submit.execute(actor, _sample.report(), operation_id="op-same")
        assert second == first
        assert second.submission_id == first.submission_id
        assert len(h.store.submissions) == 1
        assert len(h.runs.calls) == 1

        pass_h = UseCaseHarness()
        pass_h.runs.rows = [_sample.row(h.tenant_id, h.session_id)]
        p1 = await pass_h.submit.execute(actor, _sample.report(), operation_id="op-pub")
        p2 = await pass_h.submit.execute(actor, _sample.report(), operation_id="op-pub")
        assert p1 == p2
        assert p2.artifact_card is not None and p1.artifact_card is not None
        assert len(pass_h.store.submissions) == 1
        assert len(pass_h.store.publications) == 1

        with pytest.raises(PlanningInputError) as exc_info:
            await pass_h.submit.execute(
                actor, _sample.report(goal="完全不同的目标函数"), operation_id="op-pub"
            )
        assert exc_info.value.details.get("category") == "idempotency_conflict"
        assert len(pass_h.store.submissions) == 1

    async def test_without_operation_id_never_deduplicates(self) -> None:
        h = UseCaseHarness()
        h.runs.rows = [_sample.row(h.tenant_id, h.session_id)]
        actor = _sample.actor(h.tenant_id, h.session_id)
        a = await h.submit.execute(actor, _sample.report(), operation_id=None)
        b = await h.submit.execute(actor, _sample.report(), operation_id=None)
        assert a.submission_id != b.submission_id
        assert a.report_id != b.report_id
        assert len(h.store.submissions) == 2
        assert len(h.store.publications) == 2
        assert h.store.submissions[0].operation_id is None

    async def test_repository_failure_propagates(self) -> None:
        h = UseCaseHarness()
        h.runs.error = RuntimeError("postgres read failed")
        with pytest.raises(RuntimeError):
            await h.submit.execute(
                _sample.actor(h.tenant_id, h.session_id), _sample.report(), operation_id="op-e"
            )
        assert h.store.submissions == []


class TestValidateUseCase:
    async def test_validate_writes_only_audit_and_never_publishes_or_replays(self) -> None:
        h = UseCaseHarness()
        h.runs.rows = [_sample.row(h.tenant_id, h.session_id)]
        viewer = _sample.actor(h.tenant_id, h.session_id, role="viewer")

        first = await h.validate.execute(viewer, _sample.report(), tool_call_id="tc-1")
        second = await h.validate.execute(viewer, _sample.report(), tool_call_id="tc-1")
        assert isinstance(first, ValidateExperimentPlanningReportOutput)
        assert first.ok is True
        assert first.validation.status.value == "passed"
        assert first.submission_id != second.submission_id
        assert "artifact_card" not in first.model_dump()
        assert len(h.store.submissions) == 2
        assert all(s.submission_kind == "validate_only" for s in h.store.submissions)
        assert all(s.operation_id is None and s.report_id is None for s in h.store.submissions)
        assert h.store.publications == []

    async def test_validate_records_failed_verdict_as_audit(self) -> None:
        h = UseCaseHarness()
        out = await h.validate.execute(_sample.actor(h.tenant_id, h.session_id), _sample.report())
        assert out.ok is True
        assert out.validation.status.value == "indeterminate"
        assert len(h.store.submissions) == 1
        assert h.store.submissions[0].passed is False
        assert h.store.publications == []

    async def test_validate_invalid_or_missing_session_writes_nothing(self) -> None:
        h = UseCaseHarness()
        with pytest.raises(PlanningIdentityError):
            await h.validate.execute(
                _sample.actor(h.tenant_id, None, role="viewer"), _sample.report()
            )
        with pytest.raises(PlanningInputError):
            await h.validate.execute(
                _sample.actor(h.tenant_id, h.session_id, role="viewer"),
                _sample.report(bill_of_materials={"a": 1}),
            )
        assert h.store.submissions == []


class TestSearchAndReadUseCases:
    async def test_search_allows_viewer_and_validates_pagination(self) -> None:
        h = UseCaseHarness()
        actor = _sample.actor(h.tenant_id, None, role="viewer")
        await h.search.execute(actor, query="催化", limit=5, offset=10, artifact_id=None)
        assert h.store.searches[0][0] == h.tenant_id
        criteria = h.store.searches[0][1]
        assert criteria.query == "催化" and criteria.limit == 5 and criteria.offset == 10

        for limit, offset in ((0, 0), (51, 0), (True, 0), (10, -1), (10, False)):
            with pytest.raises(PlanningInputError):
                await h.search.execute(actor, None, limit, offset, None)

    async def test_get_validation_report_without_session_id_and_tenant_isolation(self) -> None:
        h = UseCaseHarness()
        h.runs.rows = [_sample.row(h.tenant_id, h.session_id)]
        submitted = await h.submit.execute(
            _sample.actor(h.tenant_id, h.session_id), _sample.report(), operation_id="op-g"
        )
        assert submitted.artifact_card is not None
        validation_id = submitted.validation.validation_id

        service_actor = PlanningActor(
            tenant_id=h.tenant_id, user_id="control-plane-validation", session_id=None
        )
        card = await h.get_report.execute(service_actor, validation_id)
        assert card == submitted.artifact_card.model_dump(mode="json")

        viewer_card = await h.get_report.execute(
            _sample.actor(h.tenant_id, None, role="viewer"), validation_id
        )
        assert viewer_card == card

        other_tenant = await h.get_report.execute(_sample.actor(str(uuid4()), None), validation_id)
        assert other_tenant is None
        assert ArtifactCard.model_validate(card).validation is not None


class FailingUseCase:
    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected collaborator failure")


class TestToolboxAndModelEdgeBranches:
    async def test_identity_and_precheck_edge_cases(self) -> None:
        with pytest.raises(PlanningIdentityError):
            PlanningActor(tenant_id="  ", user_id="u").require_tenant()

        row = RunLogRecord.from_mapping(
            {
                "tool_call_id": "tc",
                "tenant_id": "t1",
                "session_id": "s1",
                "tool_name": "solve_model",
                "mcp_server": "numerics",
                "status": "success",
                "created_at": "2026-12-29T00:00:00Z",
            }
        )
        assert row.created_at == "2026-12-29T00:00:00Z"
        assert RunLogRecord.from_mapping({"created_at": None}).created_at is None

        precheck = ReportPayloadPrecheck()
        model = precheck.parse(_sample.report())
        assert precheck.parse(model).goal == model.goal
        with pytest.raises(PlanningInputError):
            precheck.parse("not-a-mapping")  # type: ignore[arg-type]

        policy = PlanVerificationPolicy()
        report = policy.evaluate(
            {"goal": "incomplete"},
            [],
            PlanVerificationContext(tenant_id="t1", session_id="s1", validation_id="v-1"),
        )
        assert report.status.value == "failed" and report.passed is False
        ValidationReport.model_validate(report.model_dump(mode="json"))

        builder = ReportPublicationBuilder()
        assert builder.normalize_operation_id(None) is None
        assert builder.normalize_operation_id("   ") is None
        assert builder.normalize_operation_id(" op-9 ") == "op-9"
        with pytest.raises(PlanningInputError):
            builder.normalize_operation_id("x" * 201)

    async def test_toolbox_unready_and_failure_envelopes(self) -> None:
        unready = PlanningToolbox()
        for res in (
            await unready.submit_experiment_planning_report({}),
            await unready.validate_experiment_planning_report({}),
            await unready.search_experiment_planning_reports(),
            await unready.get_validation_report("v"),
        ):
            err = MCPErrorEnvelope.model_validate(res)
            assert err.error.code.value == "UPSTREAM_UNAVAILABLE" and err.error.retryable

        failing = FailingUseCase()
        broken = PlanningToolbox(failing, failing, failing, failing)
        for res in (
            await broken.submit_experiment_planning_report({}),
            await broken.validate_experiment_planning_report({}),
            await broken.search_experiment_planning_reports(),
            await broken.get_validation_report("v"),
        ):
            err = MCPErrorEnvelope.model_validate(res)
            assert err.error.code.value == "UPSTREAM_UNAVAILABLE"

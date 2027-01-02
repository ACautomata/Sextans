from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
from planning.application.reporting.model import (
    PlanningActor,
    PlanningForbiddenError,
    PlanningIdentityError,
    PlanningInputError,
    ReportPayloadPrecheck,
    ReportPublicationBuilder,
    ReportPublicationRecord,
    ReportSubmissionRecord,
    SearchCriteria,
    SearchPage,
)
from planning.application.reporting.repository import (
    ReportTransaction,
)
from planning.application.reporting.use_case import (
    SearchExperimentPlanningReports,
    SubmitExperimentPlanningReport,
)
from planning.server import PlanningToolbox
from sextans.contracts import (
    ArtifactCard,
    MCPErrorEnvelope,
    SubmitExperimentPlanningReportOutput,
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


class FakeReportTransaction:
    def __init__(self, store: FakeReportStore) -> None:
        self._store = store

    async def find_submission_by_operation(
        self, tenant_id: str, operation_id: str | None
    ) -> ReportSubmissionRecord | None:
        if operation_id is None:
            return None
        for item in self._store.submissions:
            if item.tenant_id == tenant_id and item.operation_id == operation_id:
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
        self.error: Exception | None = None

    @asynccontextmanager
    async def transaction(self, tenant_id: str, lock_key: str) -> AsyncIterator[ReportTransaction]:
        if self.error is not None:
            raise self.error
        self.lock_keys.append(lock_key)
        yield FakeReportTransaction(self)

    async def search_publications(self, tenant_id: str, criteria: SearchCriteria) -> SearchPage:
        self.searches.append((tenant_id, criteria))
        return SearchPage(items=[], total=0)


class UseCaseHarness:
    def __init__(self) -> None:
        self.tenant_id = str(uuid4())
        self.session_id = str(uuid4())
        self.store = FakeReportStore()
        self.submit = SubmitExperimentPlanningReport(self.store)
        self.search = SearchExperimentPlanningReports(self.store)


class TestSubmitUseCase:
    async def test_submit_persists_audit_and_plain_artifact_card(self) -> None:
        h = UseCaseHarness()
        out = await h.submit.execute(
            _sample.actor(h.tenant_id, h.session_id),
            _sample.report(),
            operation_id="op-1",
            tool_call_id="tc-call-submit",
        )
        assert isinstance(out, SubmitExperimentPlanningReportOutput)
        assert out.ok is True and out.published is True
        assert out.report_id is not None
        card = out.artifact_card
        assert card is not None
        assert str(card.artifact_id) == out.report_id
        assert card.artifact_type.value == "experiment_planning_report"
        assert card.validation is None
        assert card.validation_state.value == "unverified"
        ArtifactCard.model_validate(card.model_dump(mode="json"))
        _sample.assert_clean_reason(out.reason)
        assert "validation" not in out.model_dump(mode="json")

        assert len(h.store.submissions) == 1
        sub = h.store.submissions[0]
        assert sub.operation_id == "op-1"
        assert sub.tool_call_id == "tc-call-submit"
        assert sub.report_id == out.report_id
        assert sub.input_hash == ValidationReport.canonical_hash(card.payload)
        _sample.assert_clean_reason(sub.reason)

        assert len(h.store.publications) == 1
        pub = h.store.publications[0]
        assert pub.artifact_id == out.report_id
        assert pub.report_id == out.report_id
        assert pub.submission_id == sub.submission_id
        assert pub.card == card.model_dump(mode="json")
        assert h.store.lock_keys == [f"{h.tenant_id}:op-1"]

    async def test_submit_accepts_optional_fields_and_removed_run_ids_are_rejected(self) -> None:
        h = UseCaseHarness()
        actor = _sample.actor(h.tenant_id, h.session_id)
        out = await h.submit.execute(
            actor,
            _sample.report(objective_constraints=[], exploratory_notes="探索性备注"),
            operation_id="op-extra",
        )
        assert out.published is True
        for bad in (
            _sample.report(
                run_refs=[
                    {
                        "tool_call_id": "tc-solve-1",
                        "run_id": "run-1",
                        "purpose": "正式求解",
                    }
                ]
            ),
            _sample.report(
                quoted_metrics=[
                    {
                        "name": "目标产物收率",
                        "metric_key": "yield_rate",
                        "value": 1.25,
                        "unit": "1",
                        "run_id": "run-1",
                        "tool_call_id": "tc-solve-1",
                    }
                ]
            ),
        ):
            with pytest.raises(PlanningInputError):
                await h.submit.execute(actor, bad, operation_id="op-bad")
        assert len(h.store.submissions) == 1
        assert len(h.store.publications) == 1

    async def test_viewer_forbidden_before_any_repository_call(self) -> None:
        h = UseCaseHarness()
        with pytest.raises(PlanningForbiddenError):
            await h.submit.execute(
                _sample.actor(h.tenant_id, h.session_id, role="viewer"), _sample.report()
            )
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
            _sample.report(goal="  "),
            _sample.report(quoted_metrics=[]),
        ):
            with pytest.raises(PlanningInputError):
                await h.submit.execute(
                    _sample.actor(h.tenant_id, h.session_id), bad, operation_id="op-bad"
                )
        assert h.store.submissions == []
        assert h.store.publications == []

    async def test_idempotent_replay_returns_first_result_and_detects_conflict(self) -> None:
        h = UseCaseHarness()
        actor = _sample.actor(h.tenant_id, h.session_id)
        first = await h.submit.execute(actor, _sample.report(), operation_id="op-same")
        assert first.published is True
        second = await h.submit.execute(actor, _sample.report(), operation_id="op-same")
        assert second == first
        assert second.submission_id == first.submission_id
        assert len(h.store.submissions) == 1
        assert len(h.store.publications) == 1

        with pytest.raises(PlanningInputError) as exc_info:
            await h.submit.execute(
                actor, _sample.report(goal="完全不同的目标函数"), operation_id="op-same"
            )
        assert exc_info.value.details.get("category") == "idempotency_conflict"
        assert len(h.store.submissions) == 1

    async def test_without_operation_id_never_deduplicates(self) -> None:
        h = UseCaseHarness()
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
        h.store.error = RuntimeError("postgres transaction failed")
        with pytest.raises(RuntimeError):
            await h.submit.execute(
                _sample.actor(h.tenant_id, h.session_id), _sample.report(), operation_id="op-e"
            )
        assert h.store.submissions == []


class TestSearchUseCase:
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


class FailingUseCase:
    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected collaborator failure")


class TestToolboxAndModelEdgeBranches:
    async def test_identity_and_precheck_edge_cases(self) -> None:
        with pytest.raises(PlanningIdentityError):
            PlanningActor(tenant_id="  ", user_id="u").require_tenant()

        precheck = ReportPayloadPrecheck()
        model = precheck.parse(_sample.report())
        assert precheck.parse(model).goal == model.goal
        with pytest.raises(PlanningInputError):
            precheck.parse("not-a-mapping")  # type: ignore[arg-type]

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
            await unready.search_experiment_planning_reports(),
        ):
            err = MCPErrorEnvelope.model_validate(res)
            assert err.error.code.value == "UPSTREAM_UNAVAILABLE" and err.error.retryable
        assert not hasattr(unready, "validate_experiment_planning_report")
        assert not hasattr(unready, "get_validation_report")

        failing = FailingUseCase()
        broken = PlanningToolbox(failing, failing)
        for res in (
            await broken.submit_experiment_planning_report({}),
            await broken.search_experiment_planning_reports(),
        ):
            err = MCPErrorEnvelope.model_validate(res)
            assert err.error.code.value == "UPSTREAM_UNAVAILABLE"

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import Any

from runtime.app.artifacts import ArtifactPublisher
from runtime.app.review import rules as review_rules_module
from runtime.app.review.model import (
    ConfirmedSolveIndex,
    ReviewContext,
    ReviewRequest,
    SolveRunReference,
)
from runtime.app.review.rules import NumericalPlanReferenceRule


class TestArtifactPublisherDeadBranchRemoved:
    def test_planning_report_not_in_generic_domain_candidate_branch(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "runtime/app/artifacts.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        domain_candidate_assigns = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "domain_candidate"
                for target in node.targets
            )
        ]
        assert len(domain_candidate_assigns) == 1
        assigned = domain_candidate_assigns[0].value
        if isinstance(assigned, ast.Compare):
            assert len(assigned.comparators) == 1
            assigned = assigned.comparators[0]
        assert isinstance(assigned, (ast.Set, ast.Tuple, ast.List))
        attr_names = [
            element.attr
            for element in assigned.elts
            if isinstance(element, ast.Attribute)
        ]
        assert "EXPERIMENT_PLANNING_REPORT" not in attr_names
        assert "FORMULATION_CANDIDATES" in attr_names
        assert "MOLECULE_CANDIDATES" in attr_names


class TestNumericalPlanReferenceDomainTypes:
    def context(self, **overrides: Any) -> ReviewContext:
        base: dict[str, Any] = {
            "tenant_id": "t1",
            "user_id": "u1",
            "session_id": "s1",
            "active_skills": (),
            "batch_tool_calls": (
                {"tool_call_id": "tc-sub", "tool_name": "submit_experiment_planning_report"},
            ),
        }
        base.update(overrides)
        return ReviewContext(**base)

    def request(self, refs: Any) -> ReviewRequest:
        return ReviewRequest(
            tool_call_id="tc-sub",
            tool_name="submit_experiment_planning_report",
            args={"report": {"run_refs": refs}},
        )

    def test_reference_and_index_value_objects(self) -> None:
        ref = SolveRunReference.from_raw({"tool_call_id": "tc-1", "run_id": "r-1"})
        assert ref.tool_call_id == "tc-1"
        assert ref.run_id == "r-1"
        assert ref.has_tool_call_id
        assert not ref.in_flight(frozenset())
        assert ref.in_flight(frozenset({"tc-1"}))

        non_mapping = SolveRunReference.from_raw("not-a-mapping")
        assert not non_mapping.has_tool_call_id
        blank = SolveRunReference.from_raw({"tool_call_id": "", "run_id": "r"})
        assert not blank.has_tool_call_id

        index = ConfirmedSolveIndex.from_rows(
            (
                {"tool_call_id": "tc-1", "run_id": "r-old"},
                "bad-row",
                {"tool_call_id": None, "run_id": "r-none"},
                {"tool_call_id": "tc-1", "run_id": "r-1"},
                {"tool_call_id": "", "run_id": "r-blank"},
            )
        )
        found = index.resolve(ref)
        assert found is not None
        assert found.matches_run("r-1")
        assert not found.matches_run("r-other")
        assert index.resolve(non_mapping) is None
        assert index.resolve(blank) is None

    def test_rule_preserves_gate_decisions_without_repeated_extraction(self) -> None:
        source = inspect.getsource(NumericalPlanReferenceRule)
        assert source.count('ref.get("tool_call_id")') == 0
        assert "SolveRunReference" in source
        assert "ConfirmedSolveIndex" in source
        assert not hasattr(review_rules_module, "_SolveRunReference")

        rule = NumericalPlanReferenceRule()
        confirmed = ({"tool_call_id": "tc-1", "run_id": "r-1"},)

        def check(refs: Any, **overrides: Any):
            values = {"confirmed_solve_runs": confirmed, **overrides}
            ctx = self.context(**values)
            return rule.check(self.request(refs), ctx)

        # In-flight check precedes ledger / not-succeeded check.
        inflight = check(
            [{"tool_call_id": "tc-run", "run_id": "r"}],
            in_flight_solve_tool_call_ids=frozenset({"tc-run"}),
        )
        assert inflight is not None and inflight.code == "CITED_RUN_STILL_RUNNING"

        for bad_refs in (
            ["not-a-mapping"],
            [{"run_id": "r-1"}],
            [{"tool_call_id": "", "run_id": "r-1"}],
            [{"tool_call_id": None, "run_id": "r-1"}],
            [{"tool_call_id": "tc-missing", "run_id": "r-1"}],
        ):
            violation = check(bad_refs)
            assert violation is not None
            assert violation.code == "CITED_RUN_NOT_SUCCEEDED"

        # Blank confirmed tool_call_id never makes a blank reference valid.
        blank_confirmed = check(
            [{"tool_call_id": "", "run_id": "r-1"}],
            confirmed_solve_runs=({"tool_call_id": "", "run_id": "r-1"},),
        )
        assert blank_confirmed is not None
        assert blank_confirmed.code == "CITED_RUN_NOT_SUCCEEDED"

        mismatch = check([{"tool_call_id": "tc-1", "run_id": "r-other"}])
        assert mismatch is not None and mismatch.code == "CITED_RUN_ID_MISMATCH"

        # Falsy numeric run_id and None run_id normalize identically to prior gate.
        null_run = check(
            [{"tool_call_id": "tc-1", "run_id": None}],
            confirmed_solve_runs=({"tool_call_id": "tc-1", "run_id": None},),
        )
        assert null_run is None

        ok = check([{"tool_call_id": "tc-1", "run_id": "r-1"}])
        assert ok is None
        assert ArtifactPublisher is not None

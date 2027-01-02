from __future__ import annotations

import ast
import inspect
from pathlib import Path

from runtime.app.artifacts import ArtifactPublisher
from runtime.app.review import model as review_model_module
from runtime.app.review import rules as review_rules_module
from runtime.app.review.model import ReviewContext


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


class TestPlanningDeVerificationRemovals:
    def test_plan_reference_rule_and_domain_types_removed(self) -> None:
        assert not hasattr(review_rules_module, "NumericalPlanReferenceRule")
        assert "NumericalPlanReferenceRule" not in inspect.getsource(review_rules_module)
        for name in ("SolveRunReference", "SolveRunRecord", "ConfirmedSolveIndex"):
            assert not hasattr(review_model_module, name)
        assert "in_flight_solve_tool_call_ids" not in ReviewContext.__dataclass_fields__
        assert "NumericalPlanReferenceRule" not in inspect.getsource(
            review_rules_module.DeterministicReviewRules.default
        )
        assert ArtifactPublisher is not None


class TestTeamTaskEvidenceGateRemovals:
    def test_rule_context_fields_and_sources_removed(self) -> None:
        assert not hasattr(review_rules_module, "NumericalTeamTaskCompletionRule")
        assert "NumericalTeamTaskCompletionRule" not in inspect.getsource(review_rules_module)
        assert "NumericalTeamTaskCompletionRule" not in inspect.getsource(
            review_rules_module.DeterministicReviewRules.default
        )
        for field in (
            "confirmed_solve_runs",
            "solve_records_loaded",
            "team_tasks",
            "team_tasks_loaded",
            "verified_planning_report_ids",
        ):
            assert field not in ReviewContext.__dataclass_fields__

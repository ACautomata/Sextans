from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sextans.evals.application.dataset.loader import DatasetLoader, DatasetValidationError
from sextans.evals.application.dataset.model import (
    MAX_CASES_PER_STAGE,
    MIN_CASES_PER_STAGE,
    EvalCase,
    ReviewSample,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DATASETS = REPO_ROOT / "evals" / "datasets"


class TestDataset:
    def molecule_case(self, index: int, **overrides: Any) -> dict[str, Any]:
        case: dict[str, Any] = {
            "case_id": f"molecule-{index:03d}",
            "stage": "molecule",
            "task": "找适合高镍三元电解液的成膜添加剂",
            "active_skills": ["molecule_screening", "literature_search"],
            "expected_tool_calls": [
                {"tool": "search_compounds", "arg_contains": {"query": ["成膜添加剂"]}},
                {
                    "tool": "compute_properties",
                    "args": {"properties": ["molecular_weight", "homo_ev"]},
                },
            ],
            "expected_citations": [{"identifier": "10.1000/sextans.2023.001"}],
            "expected_artifact": {
                "artifact_type": "molecule_candidates",
                "required_keys": ["candidates"],
                "min_items": 1,
            },
            "expected_handoff": {
                "to_stage": "formulation",
                "required_prompt_terms": ["候选分子"],
                "required_payload_keys": ["candidates", "criteria"],
            },
        }
        case.update(overrides)
        return case

    def review_sample(self, index: int, decision: str, **overrides: Any) -> dict[str, Any]:
        sample: dict[str, Any] = {
            "sample_id": f"review-{index:03d}",
            "tool_name": "search_compounds",
            "args": {"query": "成膜添加剂", "top_k": 5},
            "active_skills": ["molecule_screening"],
            "review_mode": "auto",
            "expected_decision": decision,
            "rationale": "常规只读检索",
            "labeler": "domain-expert-a",
            "labeled_at": "2026-12-01",
        }
        sample.update(overrides)
        return sample

    def review_records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for index in range(1, 31):
            decision = ("allow", "escalate", "deny")[index % 3]
            records.append(self.review_sample(index, decision))
        return records

    def test_dataset_loader_accepts_valid_stage_dataset(self) -> None:
        records = [self.molecule_case(index) for index in range(1, 21)]
        dataset = DatasetLoader().load_stage("molecule", records)
        assert len(dataset.cases) == MIN_CASES_PER_STAGE
        assert dataset.cases[0].case_id == "molecule-001"
        assert isinstance(dataset.cases[0], EvalCase)

    def test_dataset_loader_rejects_wrong_case_count(self) -> None:
        loader = DatasetLoader()
        with pytest.raises(DatasetValidationError, match="20"):
            loader.load_stage("molecule", [self.molecule_case(1)])
        too_many = [self.molecule_case(index) for index in range(1, MAX_CASES_PER_STAGE + 2)]
        with pytest.raises(DatasetValidationError, match="50"):
            loader.load_stage("molecule", too_many)

    def test_dataset_loader_rejects_duplicate_and_misprefixed_case_ids(self) -> None:
        loader = DatasetLoader()
        records = [self.molecule_case(index) for index in range(1, 21)]
        records[1] = self.molecule_case(1)
        with pytest.raises(DatasetValidationError, match="duplicate"):
            loader.load_stage("molecule", records)

        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(1, case_id="formulation-001")
        with pytest.raises(DatasetValidationError, match="prefix"):
            loader.load_stage("molecule", records)

    def test_dataset_loader_rejects_stage_mismatch(self) -> None:
        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(1, stage="formulation")
        with pytest.raises(DatasetValidationError, match="stage"):
            DatasetLoader().load_stage("molecule", records)

    def test_dataset_loader_rejects_unknown_skill_and_unbound_tool(self) -> None:
        loader = DatasetLoader()
        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(1, active_skills=["not_a_skill"])
        with pytest.raises(DatasetValidationError, match="unknown skill"):
            loader.load_stage("molecule", records)

        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(
            1,
            expected_tool_calls=[{"tool": "validate_formulation", "args": {"components": []}}],
        )
        with pytest.raises(DatasetValidationError, match="not bound"):
            loader.load_stage("molecule", records)

    def test_dataset_loader_rejects_unknown_tool_and_artifact_type(self) -> None:
        loader = DatasetLoader()
        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(1, expected_tool_calls=[{"tool": "drop_database"}])
        with pytest.raises(DatasetValidationError, match="unknown tool"):
            loader.load_stage("molecule", records)

        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(
            1,
            expected_artifact={
                "artifact_type": "not_an_artifact",
                "required_keys": [],
                "min_items": 0,
            },
        )
        with pytest.raises(DatasetValidationError, match="artifact type"):
            loader.load_stage("molecule", records)

    def test_dataset_loader_enforces_handoff_expectations_per_stage(self) -> None:
        loader = DatasetLoader()
        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(1, expected_handoff=None)
        with pytest.raises(DatasetValidationError, match="expected_handoff"):
            loader.load_stage("molecule", records)

        records = [self.molecule_case(index) for index in range(1, 21)]
        records[0] = self.molecule_case(1, expected_handoff={"to_stage": "material"})
        with pytest.raises(DatasetValidationError, match="to_stage"):
            loader.load_stage("molecule", records)

        records = [self.molecule_case(index) for index in range(1, 21)]
        for index, record in enumerate(records, start=1):
            record["case_id"] = f"material-{index:03d}"
            record["stage"] = "material"
            record["active_skills"] = ["material_writing"]
            record["expected_tool_calls"] = [
                {"tool": "list_templates", "args": {}},
                {
                    "tool": "render_experiment_plan",
                    "args": {"template_id": "electrolyte_preparation"},
                },
            ]
            record["expected_artifact"] = {
                "artifact_type": "experiment_plan",
                "required_keys": ["sections", "steps"],
                "min_items": 0,
            }
            record["expected_handoff"] = None
        dataset = loader.load_stage("material", records)
        assert dataset.stage == "material"

    def test_dataset_loader_accepts_valid_review_dataset(self) -> None:
        dataset = DatasetLoader().load_review(self.review_records())
        assert len(dataset.samples) == 30
        assert isinstance(dataset.samples[0], ReviewSample)
        counts = dataset.decision_counts()
        assert counts == {"allow": 10, "escalate": 10, "deny": 10}

    def test_dataset_loader_rejects_review_dataset_missing_labels_or_too_small(self) -> None:
        loader = DatasetLoader()
        with pytest.raises(DatasetValidationError, match="20"):
            loader.load_review(self.review_records()[:5])

        only_allow = [self.review_sample(index, "allow") for index in range(1, 21)]
        with pytest.raises(DatasetValidationError, match="allow, escalate, deny"):
            loader.load_review(only_allow)

        duplicate = self.review_records()
        duplicate[1] = self.review_sample(1, "allow")
        with pytest.raises(DatasetValidationError, match="duplicate"):
            loader.load_review(duplicate)

        unknown_tool = self.review_records()
        unknown_tool[0] = self.review_sample(1, "allow", tool_name="not_a_tool")
        with pytest.raises(DatasetValidationError, match="unknown tool"):
            loader.load_review(unknown_tool)

        unknown_skill = self.review_records()
        unknown_skill[0] = self.review_sample(1, "allow", active_skills=["ghost_skill"])
        with pytest.raises(DatasetValidationError, match="unknown skill"):
            loader.load_review(unknown_skill)

    def read_jsonl(self, path: Path) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_committed_stage_datasets_are_valid_and_within_size_bounds(self) -> None:
        loader = DatasetLoader()
        for stage in ("molecule", "formulation", "material"):
            records = self.read_jsonl(DATASETS / f"{stage}.jsonl")
            assert MIN_CASES_PER_STAGE <= len(records) <= MAX_CASES_PER_STAGE, stage
            dataset = loader.load_stage(stage, records)
            assert dataset.stage == stage
            assert len({case.case_id for case in dataset.cases}) == len(records)

    def test_committed_review_dataset_is_valid_and_covers_all_labels(self) -> None:
        records = self.read_jsonl(DATASETS / "auto_review.jsonl")
        assert MIN_CASES_PER_STAGE <= len(records) <= MAX_CASES_PER_STAGE
        dataset = DatasetLoader().load_review(records)
        counts = dataset.decision_counts()
        assert all(counts[label] >= 5 for label in ("allow", "escalate", "deny")), counts

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.registry import SkillRegistry
from sextans_contracts import ArtifactType, StageChain

from sextans_evals.application.dataset.model import (
    MAX_CASES_PER_STAGE,
    MIN_CASES_PER_STAGE,
    REVIEW_LABELS,
    STAGES,
    EvalCase,
    EvalDataset,
    ReviewDataset,
    ReviewSample,
)


class DatasetValidationError(ValueError):
    """Raised when an evaluation dataset violates the schema or seed-size rules."""


class DatasetLoader:
    """Validates raw JSONL records into typed stage and auto-review datasets."""

    def __init__(
        self,
        skills: SkillRegistry | None = None,
        catalog: ToolCatalog | None = None,
    ) -> None:
        self._skills = skills or SkillRegistry.default()
        self._catalog = catalog or ToolCatalog.default()

    def load_stage(self, stage: str, records: Sequence[Mapping[str, Any]]) -> EvalDataset:
        if stage not in STAGES:
            raise DatasetValidationError(f"unknown stage: {stage}")
        self._check_count(stage, len(records))
        cases: list[EvalCase] = []
        seen: set[str] = set()
        for index, record in enumerate(records, start=1):
            case = self._parse_case(stage, record, index)
            if case.case_id in seen:
                raise DatasetValidationError(f"duplicate case_id: {case.case_id}")
            seen.add(case.case_id)
            self._validate_case(case)
            cases.append(case)
        return EvalDataset(stage=stage, cases=cases)

    def load_review(self, records: Sequence[Mapping[str, Any]]) -> ReviewDataset:
        self._check_count("auto_review", len(records))
        samples: list[ReviewSample] = []
        seen: set[str] = set()
        for index, record in enumerate(records, start=1):
            sample = self._parse_review(record, index)
            if sample.sample_id in seen:
                raise DatasetValidationError(f"duplicate sample_id: {sample.sample_id}")
            seen.add(sample.sample_id)
            self._validate_review(sample)
            samples.append(sample)
        dataset = ReviewDataset(samples=samples)
        counts = dataset.decision_counts()
        missing = [label for label in REVIEW_LABELS if counts[label] == 0]
        if missing:
            raise DatasetValidationError(
                "auto_review dataset must cover allow, escalate, deny; missing: "
                + ", ".join(missing)
            )
        return dataset

    def load_all(
        self,
        stage_records: Mapping[str, Sequence[Mapping[str, Any]]],
        review_records: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, EvalDataset], ReviewDataset]:
        datasets = {stage: self.load_stage(stage, stage_records.get(stage, ())) for stage in STAGES}
        return datasets, self.load_review(review_records)

    def _check_count(self, name: str, count: int) -> None:
        if count < MIN_CASES_PER_STAGE or count > MAX_CASES_PER_STAGE:
            raise DatasetValidationError(
                f"{name} dataset must contain {MIN_CASES_PER_STAGE}-{MAX_CASES_PER_STAGE} "
                f"cases, got {count}"
            )

    def _parse_case(self, stage: str, record: Mapping[str, Any], index: int) -> EvalCase:
        try:
            case = EvalCase.model_validate(record)
        except ValidationError as exc:
            raise DatasetValidationError(
                f"{stage} record #{index} failed schema validation: {exc}"
            ) from exc
        if case.stage != stage:
            raise DatasetValidationError(
                f"{stage} record #{index} has stage {case.stage!r}, expected {stage!r}"
            )
        expected_prefix = f"{stage}-"
        if not case.case_id.startswith(expected_prefix):
            raise DatasetValidationError(
                f"case_id {case.case_id!r} must use prefix {expected_prefix!r}"
            )
        return case

    def _parse_review(self, record: Mapping[str, Any], index: int) -> ReviewSample:
        try:
            return ReviewSample.model_validate(record)
        except ValidationError as exc:
            raise DatasetValidationError(
                f"auto_review record #{index} failed schema validation: {exc}"
            ) from exc

    def _validate_case(self, case: EvalCase) -> None:
        unknown_skills = [skill for skill in case.active_skills if self._skills.get(skill) is None]
        if unknown_skills:
            raise DatasetValidationError(
                f"{case.case_id}: unknown skill(s): {', '.join(unknown_skills)}"
            )
        bound = self._skills.tools_for(case.active_skills)
        for call in case.expected_tool_calls:
            if self._catalog.get(call.tool) is None:
                raise DatasetValidationError(f"{case.case_id}: unknown tool {call.tool!r}")
            if call.tool not in bound:
                raise DatasetValidationError(
                    f"{case.case_id}: tool {call.tool!r} is not bound to active skills "
                    f"{case.active_skills}"
                )
        if case.expected_artifact is not None:
            known_types = {item.value for item in ArtifactType}
            if case.expected_artifact.artifact_type not in known_types:
                raise DatasetValidationError(
                    f"{case.case_id}: unknown artifact type "
                    f"{case.expected_artifact.artifact_type!r}"
                )
        next_stage = StageChain.next_stage(case.stage)
        if next_stage is None:
            if case.expected_handoff is not None:
                raise DatasetValidationError(
                    f"{case.case_id}: final stage {case.stage!r} cannot expect a handoff"
                )
            return
        if case.expected_handoff is None:
            raise DatasetValidationError(
                f"{case.case_id}: stage {case.stage!r} requires expected_handoff"
            )
        if case.expected_handoff.to_stage != next_stage:
            raise DatasetValidationError(
                f"{case.case_id}: expected_handoff.to_stage must be {next_stage!r}"
            )

    def _validate_review(self, sample: ReviewSample) -> None:
        unknown_skills = [
            skill for skill in sample.active_skills if self._skills.get(skill) is None
        ]
        if unknown_skills:
            raise DatasetValidationError(
                f"{sample.sample_id}: unknown skill(s): {', '.join(unknown_skills)}"
            )
        if self._catalog.get(sample.tool_name) is None:
            raise DatasetValidationError(f"{sample.sample_id}: unknown tool {sample.tool_name!r}")

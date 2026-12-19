from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sextans_evals.application.dataset.loader import DatasetLoader
from sextans_evals.application.dataset.model import STAGES, EvalDataset, ReviewDataset


class JsonlDatasetStore:
    """Reads the committed JSONL evaluation datasets from disk and validates them."""

    def __init__(self, directory: Path, loader: DatasetLoader | None = None) -> None:
        self._directory = directory
        self._loader = loader or DatasetLoader()

    @classmethod
    def default(cls) -> JsonlDatasetStore:
        return cls(Path(__file__).resolve().parents[5] / "evals" / "datasets")

    @property
    def directory(self) -> Path:
        return self._directory

    def read_records(self, path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            raise FileNotFoundError(f"dataset file not found: {path}")
        records: list[dict[str, Any]] = []
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number} is not valid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError(f"{path}:{line_number} must be a JSON object")
            records.append(parsed)
        return records

    def load_stage(self, stage: str) -> EvalDataset:
        return self._loader.load_stage(stage, self.read_records(self._directory / f"{stage}.jsonl"))

    def load_review(self) -> ReviewDataset:
        return self._loader.load_review(self.read_records(self._directory / "auto_review.jsonl"))

    def load_all(self) -> tuple[dict[str, EvalDataset], ReviewDataset]:
        datasets = {stage: self.load_stage(stage) for stage in STAGES}
        return datasets, self.load_review()

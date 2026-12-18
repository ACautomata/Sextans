from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sextans_evals.application.report.model import EvalReport
from sextans_evals.application.report.renderer import ReportRenderer

REPORT_JSON_NAME = "eval-report.json"
REPORT_MARKDOWN_NAME = "eval-report.md"


@dataclass(frozen=True)
class ReportFiles:
    json_path: Path
    markdown_path: Path


class ReportWriter:
    """Writes JSON and Markdown evaluation reports to a non-committed output directory."""

    def __init__(self, output_dir: Path, renderer: ReportRenderer | None = None) -> None:
        self._output_dir = output_dir
        self._renderer = renderer or ReportRenderer()

    @classmethod
    def default(cls) -> ReportWriter:
        return cls(Path(__file__).resolve().parents[5] / "evals" / "reports")

    def write(self, report: EvalReport) -> ReportFiles:
        self._output_dir.mkdir(parents=True, exist_ok=True)
        json_path = self._output_dir / REPORT_JSON_NAME
        markdown_path = self._output_dir / REPORT_MARKDOWN_NAME
        json_path.write_text(self._renderer.to_json(report), encoding="utf-8")
        markdown_path.write_text(self._renderer.to_markdown(report), encoding="utf-8")
        return ReportFiles(json_path=json_path, markdown_path=markdown_path)

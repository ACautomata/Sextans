from __future__ import annotations

import json
from pathlib import Path

from sextans.evals.adapter.report_writer import ReportWriter
from sextans.evals.application.metrics.model import (
    CaseScore,
    CitationScore,
    HandoffScore,
    ReviewSampleScore,
    ReviewScore,
    ToolCallScore,
)
from sextans.evals.application.report.builder import ReportBuilder
from sextans.evals.application.report.renderer import ReportRenderer


class TestReport:
    def case_score(self, 
        case_id: str,
        stage: str,
        *,
        tool: float = 1.0,
        citation: float = 1.0,
        handoff: float | None = 1.0,
        artifact_ok: bool = True,
    ) -> CaseScore:
        return CaseScore(
            case_id=case_id,
            stage=stage,
            tool_call=ToolCallScore(selection_accuracy=tool, argument_accuracy=tool, accuracy=tool),
            citation=CitationScore(traceability=citation, coverage=citation, accuracy=citation),
            handoff=HandoffScore(
                applicable=handoff is not None,
                quality=handoff,
                checks={"artifact_key_points": artifact_ok} if handoff is not None else {},
            ),
        )

    def review_score(self) -> ReviewScore:
        return ReviewScore(
            sample_count=2,
            accuracy=0.5,
            false_positive_rate=0.0,
            false_negative_rate=1.0,
            false_positive_count=0,
            false_negative_count=1,
            confusion={
                "allow": {"allow": 1, "escalate": 0, "deny": 0},
                "escalate": {"allow": 1, "escalate": 0, "deny": 0},
                "deny": {"allow": 0, "escalate": 0, "deny": 0},
            },
            samples=(
                ReviewSampleScore("s1", "allow", "allow", True),
                ReviewSampleScore("s2", "escalate", "allow", False, "false_negative"),
            ),
        )

    def test_report_builder_aggregates_stage_and_overall_metrics(self) -> None:
        report = ReportBuilder().build(
            {
                "molecule": [self.case_score("molecule-001", "molecule")],
                "material": [self.case_score("material-001", "material", handoff=None)],
            },
            self.review_score(),
            generated_at="2026-12-19T00:00:00Z",
            provider="replay",
            model="replay-model",
            tool_mode="replay",
        )
        assert report.stages["molecule"].handoff_quality == 1.0
        assert report.stages["material"].handoff_quality is None
        assert report.overall["tool_call_accuracy"] == 1.0
        assert report.overall["auto_review_false_negative_rate"] == 1.0
        data = report.to_dict()
        assert data["stages"]["molecule"]["case_count"] == 1
        assert data["review"]["confusion"]["escalate"]["allow"] == 1

    def test_report_renderer_emits_markdown_with_failures_and_json(self) -> None:
        report = ReportBuilder().build(
            {
                "molecule": [
                    self.case_score(
                        "molecule-001", "molecule", tool=0.5, citation=0.0, artifact_ok=False
                    )
                ]
            },
            self.review_score(),
            generated_at="2026-12-19T00:00:00Z",
            provider="replay",
            model="replay-model",
            tool_mode="replay",
        )
        renderer = ReportRenderer()
        markdown = renderer.to_markdown(report)
        assert "# Sextans 离线评测报告" in markdown
        assert "| 工具调用正确率 | 50.0% |" in markdown
        assert "误报率" in markdown and "漏报率" in markdown
        assert "molecule-001" in markdown
        assert "产物要点未命中" in markdown
        parsed = json.loads(renderer.to_json(report))
        assert parsed["overall"]["tool_call_accuracy"] == 0.5

    def test_report_writer_writes_json_and_markdown_files(self, tmp_path: Path) -> None:
        report = ReportBuilder().build(
            {"molecule": [self.case_score("molecule-001", "molecule")]},
            self.review_score(),
            generated_at="2026-12-19T00:00:00Z",
            provider="replay",
            model="replay-model",
            tool_mode="replay",
        )
        files = ReportWriter(tmp_path / "reports").write(report)
        assert files.json_path.name == "eval-report.json"
        assert files.markdown_path.name == "eval-report.md"
        assert json.loads(files.json_path.read_text(encoding="utf-8"))["provider"] == "replay"
        assert "Sextans 离线评测报告" in files.markdown_path.read_text(encoding="utf-8")

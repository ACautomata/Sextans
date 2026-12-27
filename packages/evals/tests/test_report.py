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
        artifact_ok: bool | None = True,
    ) -> CaseScore:
        checks: dict[str, bool] = {}
        if artifact_ok is not None:
            checks["artifact_key_points"] = artifact_ok
        return CaseScore(
            case_id=case_id,
            stage=stage,
            tool_call=ToolCallScore(selection_accuracy=tool, argument_accuracy=tool, accuracy=tool),
            citation=CitationScore(traceability=citation, coverage=citation, accuracy=citation),
            handoff=HandoffScore(
                applicable=handoff is not None,
                quality=handoff,
                checks=checks,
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

    def test_artifact_accuracy_uses_only_cases_with_expected_artifact(self) -> None:
        report = ReportBuilder().build(
            {
                "molecule": [
                    self.case_score("molecule-001", "molecule", artifact_ok=True),
                    self.case_score("molecule-002", "molecule", artifact_ok=False),
                    self.case_score("molecule-003", "molecule", artifact_ok=None),
                ],
                "material": [
                    self.case_score("material-001", "material", handoff=None, artifact_ok=True),
                    self.case_score("material-002", "material", handoff=None, artifact_ok=None),
                ],
            },
            self.review_score(),
            generated_at="2026-12-19T00:00:00Z",
            provider="replay",
            model="replay-model",
            tool_mode="replay",
        )
        assert report.stages["molecule"].artifact_accuracy == 0.5
        assert report.stages["material"].artifact_accuracy == 1.0
        assert report.overall["artifact_accuracy"] == 2 / 3
        assert report.overall["tool_call_accuracy"] == 1.0
        assert report.stages["molecule"].handoff_quality == 1.0
        data = report.to_dict()
        molecule_cases = {case["case_id"]: case for case in data["stages"]["molecule"]["cases"]}
        assert molecule_cases["molecule-001"]["artifact_applicable"] is True
        assert molecule_cases["molecule-001"]["artifact_ok"] is True
        assert molecule_cases["molecule-002"]["artifact_applicable"] is True
        assert molecule_cases["molecule-002"]["artifact_ok"] is False
        assert molecule_cases["molecule-003"]["artifact_applicable"] is False
        assert molecule_cases["molecule-003"]["artifact_ok"] is None
        assert "artifact_key_points" not in molecule_cases["molecule-003"]["handoff_checks"]

    def test_artifact_accuracy_is_null_when_no_case_declares_expected_artifact(self) -> None:
        report = ReportBuilder().build(
            {
                "molecule": [
                    self.case_score("molecule-001", "molecule", artifact_ok=None),
                    self.case_score("molecule-002", "molecule", artifact_ok=None),
                ]
            },
            self.review_score(),
            generated_at="2026-12-19T00:00:00Z",
            provider="replay",
            model="replay-model",
            tool_mode="replay",
        )
        assert report.stages["molecule"].artifact_accuracy is None
        assert report.overall["artifact_accuracy"] is None
        renderer = ReportRenderer()
        parsed = json.loads(renderer.to_json(report))
        assert parsed["stages"]["molecule"]["artifact_accuracy"] is None
        assert parsed["overall"]["artifact_accuracy"] is None
        assert parsed["stages"]["molecule"]["cases"][0]["artifact_ok"] is None
        markdown = renderer.to_markdown(report)
        assert "| 产物要点命中率 | — |" in markdown
        assert "产物要点未命中" not in markdown
        assert "全部用例在工具调用、引用、交接文档与产物要点上均满分。" in markdown

    def test_report_defaults_to_legacy_json_protocol_and_keeps_legacy_fields_readable(
        self,
    ) -> None:
        report = ReportBuilder().build(
            {"molecule": [self.case_score("molecule-001", "molecule")]},
            self.review_score(),
            generated_at="2026-12-19T00:00:00Z",
            provider="replay",
            model="replay-model",
            tool_mode="replay",
        )
        data = report.to_dict()
        assert data["tool_protocol"] == "legacy_json"
        assert data["metadata"]["tool_protocol"] == "legacy_json"
        assert data["provider"] == "replay"
        assert data["overall"]["tool_call_accuracy"] == 1.0
        markdown = ReportRenderer().to_markdown(report)
        assert "- 工具调用协议：legacy_json" in markdown

    def test_report_labels_native_protocol_in_json_metadata_and_markdown(self) -> None:
        report = ReportBuilder().build(
            {"molecule": [self.case_score("molecule-001", "molecule")]},
            self.review_score(),
            generated_at="2026-12-19T00:00:00Z",
            provider="replay",
            model="replay-model",
            tool_mode="replay",
            metadata={"tag": "native-run"},
            tool_protocol="native",
        )
        data = report.to_dict()
        assert data["tool_protocol"] == "native"
        assert data["metadata"]["tool_protocol"] == "native"
        assert data["metadata"]["tag"] == "native-run"
        markdown = ReportRenderer().to_markdown(report)
        assert "- 工具调用协议：native" in markdown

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

from __future__ import annotations

import io
import json
from pathlib import Path

from sextans.evals.adapter.cli import EvalCli

REPO_ROOT = Path(__file__).resolve().parents[3]
DATASETS = REPO_ROOT / "evals" / "datasets"
REPLAY = REPO_ROOT / "evals" / "replay"


class TestCli:
    def run_cli(self, *args: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = EvalCli(stdout=stdout, stderr=stderr).run(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_validate_reports_dataset_counts(self) -> None:
        code, stdout, stderr = self.run_cli("validate", "--datasets-dir", str(DATASETS))
        assert code == 0
        assert stderr == ""
        assert "molecule: 20 条用例" in stdout
        assert "auto_review: 31 条人工标注样本" in stdout

    def test_cli_run_with_replay_provider_writes_reports(self, tmp_path: Path) -> None:
        code, stdout, stderr = self.run_cli(
            "run",
            "--provider",
            "replay",
            "--tools",
            "replay",
            "--datasets-dir",
            str(DATASETS),
            "--replay-dir",
            str(REPLAY),
            "--output-dir",
            str(tmp_path),
            "--tag",
            "ci-test",
        )
        assert code == 0, stderr
        assert "tool_call_accuracy: 100.0%" in stdout
        report = json.loads((tmp_path / "eval-report.json").read_text(encoding="utf-8"))
        assert report["provider"] == "replay"
        assert report["tool_protocol"] == "legacy_json"
        assert report["metadata"]["tool_protocol"] == "legacy_json"
        assert report["metadata"]["tag"] == "ci-test"
        assert set(report["stages"]) == {"molecule", "formulation", "material"}
        assert report["overall"]["tool_call_accuracy"] == 1.0
        assert report["overall"]["citation_accuracy"] == 1.0
        assert report["overall"]["handoff_quality"] == 1.0
        assert report["overall"]["auto_review_false_positive_rate"] == 0.0
        assert report["overall"]["auto_review_false_negative_rate"] == 0.0
        assert report["overall"]["artifact_accuracy"] == 1.0
        applicable = sum(
            case["artifact_applicable"] for case in report["stages"]["molecule"]["cases"]
        )
        assert applicable == 14
        assert report["review"]["sample_count"] == 31
        markdown = (tmp_path / "eval-report.md").read_text(encoding="utf-8")
        assert "自动审核误报率" in markdown

    def test_cli_run_with_replay_provider_supports_native_protocol(self, tmp_path: Path) -> None:
        code, stdout, stderr = self.run_cli(
            "run",
            "--provider",
            "replay",
            "--protocol",
            "native",
            "--tools",
            "replay",
            "--datasets-dir",
            str(DATASETS),
            "--replay-dir",
            str(REPLAY),
            "--output-dir",
            str(tmp_path),
        )
        assert code == 0, stderr
        assert "protocol=native" in stdout
        report = json.loads((tmp_path / "eval-report.json").read_text(encoding="utf-8"))
        assert report["tool_protocol"] == "native"
        assert report["metadata"]["tool_protocol"] == "native"
        assert report["overall"]["tool_call_accuracy"] == 1.0
        assert report["overall"]["citation_accuracy"] == 1.0
        assert report["overall"]["artifact_accuracy"] == 1.0
        markdown = (tmp_path / "eval-report.md").read_text(encoding="utf-8")
        assert "- 工具调用协议：native" in markdown

    def test_cli_run_can_select_stage_subset(self, tmp_path: Path) -> None:
        code, _stdout, stderr = self.run_cli(
            "run",
            "--provider",
            "replay",
            "--tools",
            "replay",
            "--stages",
            "material",
            "--datasets-dir",
            str(DATASETS),
            "--replay-dir",
            str(REPLAY),
            "--output-dir",
            str(tmp_path),
        )
        assert code == 0, stderr
        report = json.loads((tmp_path / "eval-report.json").read_text(encoding="utf-8"))
        assert list(report["stages"]) == ["material"]

    def test_cli_run_reports_null_artifact_accuracy_when_no_case_declares_artifact(
        self, tmp_path: Path
    ) -> None:
        datasets_dir = tmp_path / "datasets"
        datasets_dir.mkdir()
        for source in DATASETS.glob("*.jsonl"):
            (datasets_dir / source.name).write_text(
                source.read_text(encoding="utf-8"), encoding="utf-8"
            )
        material_records = [
            json.loads(line)
            for line in (DATASETS / "material.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        for record in material_records:
            record.pop("expected_artifact", None)
        (datasets_dir / "material.jsonl").write_text(
            "\n".join(json.dumps(record, ensure_ascii=False) for record in material_records) + "\n",
            encoding="utf-8",
        )
        output_dir = tmp_path / "reports"
        code, stdout, stderr = self.run_cli(
            "run",
            "--provider",
            "replay",
            "--tools",
            "replay",
            "--stages",
            "material",
            "--datasets-dir",
            str(datasets_dir),
            "--replay-dir",
            str(REPLAY),
            "--output-dir",
            str(output_dir),
        )
        assert code == 0, stderr
        assert "artifact_accuracy: —" in stdout
        report = json.loads((output_dir / "eval-report.json").read_text(encoding="utf-8"))
        assert report["stages"]["material"]["artifact_accuracy"] is None
        assert report["overall"]["artifact_accuracy"] is None
        assert all(case["artifact_ok"] is None for case in report["stages"]["material"]["cases"])
        markdown = (output_dir / "eval-report.md").read_text(encoding="utf-8")
        assert "| 产物要点命中率 | — |" in markdown
        assert "产物要点未命中" not in markdown

    def test_cli_run_with_scripted_provider_still_outputs_report(self, tmp_path: Path) -> None:
        code, _stdout, stderr = self.run_cli(
            "run",
            "--provider",
            "scripted",
            "--tools",
            "replay",
            "--stages",
            "molecule",
            "--datasets-dir",
            str(DATASETS),
            "--replay-dir",
            str(REPLAY),
            "--output-dir",
            str(tmp_path),
        )
        assert code == 0, stderr
        report = json.loads((tmp_path / "eval-report.json").read_text(encoding="utf-8"))
        assert report["provider"] == "scripted"
        assert report["overall"]["tool_call_accuracy"] < 1.0
        assert report["overall"]["auto_review_false_positive_rate"] > 0.0

    def test_cli_rejects_unknown_stage_and_bad_dataset(self, tmp_path: Path) -> None:
        code, _stdout, stderr = self.run_cli(
            "run",
            "--provider",
            "replay",
            "--stages",
            "unknown",
            "--datasets-dir",
            str(DATASETS),
            "--output-dir",
            str(tmp_path),
        )
        assert code == 1
        assert "unknown stage" in stderr

        code, _stdout, stderr = self.run_cli("validate", "--datasets-dir", str(tmp_path))
        assert code == 1
        assert "not found" in stderr

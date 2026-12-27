from __future__ import annotations

import json

from sextans.evals.application.report.model import EvalReport


class ReportRenderer:
    """Renders an EvalReport as JSON and Markdown."""

    def to_json(self, report: EvalReport) -> str:
        return json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"

    def to_markdown(self, report: EvalReport) -> str:
        lines = [
            "# Sextans 离线评测报告",
            "",
            f"- 生成时间：{report.generated_at}",
            f"- 模型提供方：{report.provider}",
            f"- 模型：{report.model}",
            f"- 工具模式：{report.tool_mode}",
            f"- 工具调用协议：{report.tool_protocol}",
            "",
            "## 总览",
            "",
            "| 指标 | 数值 |",
            "| --- | --- |",
            f"| 工具调用正确率 | {self._pct(report.overall.get('tool_call_accuracy'))} |",
            f"| 引用准确性 | {self._pct(report.overall.get('citation_accuracy'))} |",
            f"| 交接文档质量 | {self._pct(report.overall.get('handoff_quality'))} |",
            f"| 产物要点命中率 | {self._pct(report.overall.get('artifact_accuracy'))} |",
            f"| 自动审核准确率 | {self._pct(report.overall.get('auto_review_accuracy'))} |",
            "| 自动审核误报率 | "
            f"{self._pct(report.overall.get('auto_review_false_positive_rate'))} |",
            "| 自动审核漏报率 | "
            f"{self._pct(report.overall.get('auto_review_false_negative_rate'))} |",
            "",
            "## 分阶段指标",
            "",
            "| 阶段 | 用例数 | 工具调用 | 工具选择 | 参数正确 | 引用准确 | 引用可追溯 "
            "| 引用覆盖 | 交接质量 | 产物要点 | 编造引用 | 缺失引用 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for stage, summary in report.stages.items():
            lines.append(
                "| "
                + " | ".join(
                    [
                        stage,
                        str(summary.case_count),
                        self._pct(summary.tool_call_accuracy),
                        self._pct(summary.tool_selection_accuracy),
                        self._pct(summary.tool_argument_accuracy),
                        self._pct(summary.citation_accuracy),
                        self._pct(summary.citation_traceability),
                        self._pct(summary.citation_coverage),
                        self._pct(summary.handoff_quality),
                        self._pct(summary.artifact_accuracy),
                        str(summary.fabricated_citations),
                        str(summary.missing_citations),
                    ]
                )
                + " |"
            )
        lines.extend(
            [
                "",
                "## 自动审核（人工标注对照）",
                "",
                f"- 样本数：{report.review.sample_count}",
                f"- 准确率：{self._pct(report.review.accuracy)}",
                f"- 误报（allow 被判为 escalate/deny）：{report.review.false_positive_count} 条，"
                f"误报率 {self._pct(report.review.false_positive_rate)}",
                f"- 漏报（escalate/deny 被判为 allow）：{report.review.false_negative_count} 条，"
                f"漏报率 {self._pct(report.review.false_negative_rate)}",
                "",
                "| 人工标注 \\ 预测 | allow | escalate | deny |",
                "| --- | --- | --- | --- |",
            ]
        )
        for expected, row in report.review.confusion.items():
            lines.append(
                f"| {expected} | {row.get('allow', 0)} | {row.get('escalate', 0)} | "
                f"{row.get('deny', 0)} |"
            )
        failures = self._failures(report)
        lines.extend(["", "## 未满分的用例", ""])
        if failures:
            lines.extend(failures)
        else:
            lines.append("全部用例在工具调用、引用、交接文档与产物要点上均满分。")
        lines.append("")
        return "\n".join(lines)

    def _failures(self, report: EvalReport) -> list[str]:
        rows: list[str] = []
        for stage, summary in report.stages.items():
            for case in summary.cases:
                problems: list[str] = []
                if case.tool_call.accuracy < 1.0:
                    problems.append(
                        "工具调用: " + "; ".join(case.tool_call.mismatches or ("未匹配",))
                    )
                if case.citation.accuracy < 1.0:
                    if case.citation.fabricated:
                        problems.append("编造引用: " + ", ".join(case.citation.fabricated))
                    if case.citation.missing:
                        problems.append("缺失引用: " + ", ".join(case.citation.missing))
                if case.handoff.quality is not None and case.handoff.quality < 1.0:
                    failed = [key for key, ok in case.handoff.checks.items() if not ok]
                    problems.append("交接检查未通过: " + ", ".join(failed))
                if case.handoff.artifact_ok is False:
                    problems.append("产物要点未命中")
                if case.run_error:
                    problems.append(f"运行错误: {case.run_error}")
                if case.handoff_error:
                    problems.append(f"交接错误: {case.handoff_error}")
                if problems:
                    rows.append(f"- `{case.case_id}`（{stage}）：" + "；".join(problems))
        return rows

    @staticmethod
    def _pct(value: float | None) -> str:
        if value is None:
            return "—"
        return f"{value * 100:.1f}%"

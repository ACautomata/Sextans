from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from runtime_app.review.classifier import LlmReviewClassifier
from runtime_app.review.policy import ReviewPolicy
from runtime_app.review.rules import DeterministicReviewRules
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.registry import SkillRegistry

from sextans_evals.adapter.dataset_files import JsonlDatasetStore
from sextans_evals.adapter.mcp_tools import McpToolProvider
from sextans_evals.adapter.provider import PROVIDER_CHOICES, EvalModelFactory
from sextans_evals.adapter.release import ReleasePublisher
from sextans_evals.adapter.replay_tools import ReplayToolSet
from sextans_evals.adapter.report_writer import ReportWriter
from sextans_evals.application.dataset.loader import DatasetValidationError
from sextans_evals.application.dataset.model import STAGES, EvalDataset
from sextans_evals.application.report.model import EvalReport
from sextans_evals.application.runner.review_evaluator import ReviewPolicyEvaluator
from sextans_evals.application.runner.runner import EvalRunner
from sextans_evals.application.runner.service import EvalService

REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_DATASETS_DIR = REPO_ROOT / "evals" / "datasets"
DEFAULT_REPLAY_DIR = REPO_ROOT / "evals" / "replay"
DEFAULT_REPORT_DIR = REPO_ROOT / "evals" / "reports"
TOOL_CHOICES = ("replay", "mcp")


class EvalCli:
    """Command line entry point for validating datasets, running evals and publishing reports."""

    def __init__(self, stdout: TextIO | None = None, stderr: TextIO | None = None) -> None:
        self._stdout = stdout or sys.stdout
        self._stderr = stderr or sys.stderr

    def run(self, argv: Sequence[str] | None = None) -> int:
        parser = self._parser()
        args = parser.parse_args(list(argv) if argv is not None else None)
        try:
            if args.command == "validate":
                return self._validate(args)
            if args.command == "run":
                return asyncio.run(self._run(args))
            if args.command == "publish":
                return self._publish(args)
        except (DatasetValidationError, FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"错误：{exc}", file=self._stderr)
            return 1
        parser.print_help(self._stdout)
        return 1

    def _parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="sextans-evals",
            description="Sextans 离线评测：三阶段评测集、自动审核人工标注对照、报告输出与发布。",
        )
        sub = parser.add_subparsers(dest="command", required=True)

        validate = sub.add_parser("validate", help="校验评测集 schema 与条数")
        validate.add_argument("--datasets-dir", type=Path, default=DEFAULT_DATASETS_DIR)

        run = sub.add_parser("run", help="运行离线评测并输出 JSON/Markdown 报告")
        run.add_argument("--datasets-dir", type=Path, default=DEFAULT_DATASETS_DIR)
        run.add_argument("--replay-dir", type=Path, default=DEFAULT_REPLAY_DIR)
        run.add_argument(
            "--provider",
            choices=PROVIDER_CHOICES,
            default="env",
            help="env=共享 LLMProvider（真实内网模型）；replay=回放假模型；scripted=脚本化假模型",
        )
        run.add_argument(
            "--tools",
            choices=TOOL_CHOICES,
            default="replay",
            help="replay=内存回放工具数据；mcp=调用环境配置的真实 MCP 服务",
        )
        run.add_argument("--output-dir", type=Path, default=DEFAULT_REPORT_DIR)
        run.add_argument(
            "--stages",
            default="",
            help="逗号分隔的阶段子集（molecule,formulation,material），默认全部",
        )
        run.add_argument("--tag", default="", help="写入报告 metadata 的标签")

        publish = sub.add_parser("publish", help="将报告作为 GitHub Release 资产上传（gh CLI）")
        publish.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
        publish.add_argument("--tag", required=True)
        publish.add_argument("--repo", default=None)
        publish.add_argument("--title", default=None)
        publish.add_argument("--notes", default=None)
        return parser

    def _validate(self, args: argparse.Namespace) -> int:
        datasets, review = JsonlDatasetStore(args.datasets_dir).load_all()
        for stage, dataset in datasets.items():
            print(f"{stage}: {len(dataset.cases)} 条用例", file=self._stdout)
        counts = review.decision_counts()
        print(
            f"auto_review: {len(review.samples)} 条人工标注样本 "
            f"(allow={counts['allow']}, escalate={counts['escalate']}, deny={counts['deny']})",
            file=self._stdout,
        )
        return 0

    async def _run(self, args: argparse.Namespace) -> int:
        store = JsonlDatasetStore(args.datasets_dir)
        datasets, review = store.load_all()
        selected = self._select_stages(datasets, args.stages)
        factory = EvalModelFactory(datasets_dir=args.datasets_dir)
        bundle = factory.build(args.provider)
        try:
            tool_provider = await self._tool_provider(args.tools, args.replay_dir)
            runner = EvalRunner(bundle.main, bundle.review, tool_provider)
            policy = ReviewPolicy(
                DeterministicReviewRules.default(SkillRegistry.default(), ToolCatalog.default()),
                LlmReviewClassifier(bundle.review),
            )
            service = EvalService(runner, ReviewPolicyEvaluator(policy))
            report = await service.evaluate(
                selected,
                review,
                generated_at=datetime.now(UTC).isoformat(),
                provider=bundle.provider_label,
                model=bundle.model_label,
                tool_mode=args.tools,
                metadata={
                    "stages": list(selected),
                    "datasets_dir": str(args.datasets_dir),
                    "tag": args.tag,
                },
            )
        finally:
            await bundle.aclose()
        files = ReportWriter(args.output_dir).write(report)
        self._print_summary(report, files.json_path, files.markdown_path)
        return 0

    async def _tool_provider(self, tool_mode: str, replay_dir: Path) -> Any:
        if tool_mode == "mcp":
            provider = McpToolProvider.from_env()
            await provider.prepare()
            return provider
        return ReplayToolSet(replay_dir)

    def _select_stages(self, datasets: dict[str, EvalDataset], raw: str) -> dict[str, EvalDataset]:
        if not raw.strip():
            return datasets
        requested = [item.strip() for item in raw.split(",") if item.strip()]
        unknown = [stage for stage in requested if stage not in STAGES]
        if unknown:
            raise ValueError(f"unknown stage(s): {', '.join(unknown)}")
        return {stage: datasets[stage] for stage in requested}

    def _publish(self, args: argparse.Namespace) -> int:
        result = ReleasePublisher().publish(
            args.report_dir,
            args.tag,
            repo=args.repo,
            title=args.title,
            notes=args.notes,
        )
        for command in result.commands:
            print("$ " + " ".join(command), file=self._stdout)
        print(
            f"已发布到 Release {result.tag}：{', '.join(result.assets)}",
            file=self._stdout,
        )
        return 0

    def _print_summary(self, report: EvalReport, json_path: Path, markdown_path: Path) -> None:
        print(
            f"评测完成：provider={report.provider} model={report.model} tools={report.tool_mode}",
            file=self._stdout,
        )
        for key, value in report.overall.items():
            print(f"  {key}: {value * 100:.1f}%", file=self._stdout)
        print(f"报告已写入：{json_path}", file=self._stdout)
        print(f"           {markdown_path}", file=self._stdout)


def main() -> None:
    raise SystemExit(EvalCli().run())

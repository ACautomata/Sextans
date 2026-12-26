from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sextans.evals.adapter.report_writer import REPORT_JSON_NAME, REPORT_MARKDOWN_NAME

CommandRunner = Callable[[Sequence[str]], Any]


@dataclass(frozen=True)
class PublishResult:
    tag: str
    created_release: bool
    commands: tuple[tuple[str, ...], ...]
    assets: tuple[str, ...]


class ReleasePublisher:
    """Uploads evaluation reports as GitHub Release assets via the ``gh`` CLI.

    Reports never enter git: the workflow uploads them as CI artifacts and, on nightly
    runs, attaches them to a release tag. Tests inject a fake command runner.
    """

    def __init__(
        self,
        runner: CommandRunner | None = None,
        gh_bin: str = "gh",
    ) -> None:
        self._runner = runner or self._default_runner
        self._gh_bin = gh_bin

    @staticmethod
    def _default_runner(command: Sequence[str]) -> Any:
        return subprocess.run(list(command), check=False, capture_output=True, text=True)

    def publish(
        self,
        report_dir: Path,
        tag: str,
        *,
        repo: str | None = None,
        title: str | None = None,
        notes: str | None = None,
    ) -> PublishResult:
        json_path = report_dir / REPORT_JSON_NAME
        markdown_path = report_dir / REPORT_MARKDOWN_NAME
        missing = [str(path) for path in (json_path, markdown_path) if not path.is_file()]
        if missing:
            raise FileNotFoundError(f"report files not found: {', '.join(missing)}")
        commands: list[tuple[str, ...]] = []
        view = [self._gh_bin, "release", "view", tag]
        if repo:
            view.extend(["--repo", repo])
        commands.append(tuple(view))
        result = self._runner(view)
        created = getattr(result, "returncode", 1) != 0
        if created:
            create = [
                self._gh_bin,
                "release",
                "create",
                tag,
                "--title",
                title or f"Sextans 离线评测报告 {tag}",
                "--notes",
                notes or "离线评测报告（CI 自动生成，不入 git）。",
            ]
            if repo:
                create.extend(["--repo", repo])
            commands.append(tuple(create))
            self._run_checked(create)
        upload = [
            self._gh_bin,
            "release",
            "upload",
            tag,
            str(json_path),
            str(markdown_path),
            "--clobber",
        ]
        if repo:
            upload.extend(["--repo", repo])
        commands.append(tuple(upload))
        self._run_checked(upload)
        return PublishResult(
            tag=tag,
            created_release=created,
            commands=tuple(commands),
            assets=(str(json_path), str(markdown_path)),
        )

    def _run_checked(self, command: list[str]) -> Any:
        result = self._runner(command)
        returncode = getattr(result, "returncode", 1)
        if returncode != 0:
            stderr = str(getattr(result, "stderr", "") or "").strip()
            detail = f": {stderr}" if stderr else ""
            raise RuntimeError(
                f"gh command failed (exit {returncode}): {' '.join(command)}{detail}"
            )
        return result

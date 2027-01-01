#!/usr/bin/env python3
"""CI PR lint entry: checks branch name, PR flow, issue link and commit messages.

Config is always loaded from gitflow.toml next to this script. Repository root comes
from --root or `git rev-parse --show-toplevel` in the current working directory.
Exit codes: 0 pass, 1 rule violations, 2 usage/environment/git/config errors.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from flowrules import CommitRecord, FlowConfigParser, FlowRules, RuleViolation

CONFIG_PATH = Path(__file__).resolve().parent / "gitflow.toml"


class GitQueryError(Exception):
    """Raised when git cannot answer a read-only query."""


@dataclass(frozen=True)
class PullRequestReport:
    violations: list[RuleViolation] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def exit_code(self) -> int:
        if self.errors:
            return 2
        return 1 if self.violations else 0


class GitFlowQuery:
    """Read-only git subprocess adapter scoped to one repository root."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=self.root,
                text=True,
                capture_output=True,
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitQueryError(f"git {args[0]} timed out") from exc
        except OSError as exc:
            raise GitQueryError(f"cannot run git: {exc}") from exc

    def top_level(self) -> Path | None:
        result = self.run("rev-parse", "--show-toplevel")
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return Path(result.stdout.strip()).resolve()

    def resolve_base_ref(self, base: str) -> str | None:
        if not base or base.startswith("-"):
            return None
        for candidate in (f"origin/{base}", base):
            result = self.run("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")
            if result.returncode == 0 and result.stdout.strip():
                return candidate
        return None

    def commit_messages(self, rev_range: str) -> list[CommitRecord]:
        if not rev_range or rev_range.startswith("-"):
            raise GitQueryError(f"invalid revision range {rev_range!r}")
        result = self.run("log", "--format=%x1e%H%x00%B", rev_range)
        if result.returncode != 0:
            detail = result.stderr.strip()
            raise GitQueryError(f'cannot read commit range "{rev_range}": {detail}')
        records: list[CommitRecord] = []
        for chunk in result.stdout.split("\x1e"):
            chunk = chunk.strip("\n")
            if not chunk.strip():
                continue
            sha, sep, message = chunk.partition("\x00")
            if not sep:
                continue
            records.append(CommitRecord(sha=sha.strip(), message=message))
        return records


class PullRequestLint:
    """Coordinates range resolution with pure Git Flow PR rules."""

    def __init__(self, rules: FlowRules, git: GitFlowQuery) -> None:
        self.rules = rules
        self.git = git

    def default_range(self, base: str) -> str:
        base_ref = self.git.resolve_base_ref(base) or f"origin/{base}"
        return f"{base_ref}..HEAD"

    def check(self, head: str, base: str, body: str, rev_range: str | None = None) -> PullRequestReport:
        should_check = not self.rules.is_sync_pr(head, base)
        commits: list[CommitRecord] | None = None
        errors: list[str] = []
        if should_check:
            try:
                commits = self.git.commit_messages(rev_range or self.default_range(base))
            except GitQueryError as exc:
                errors.append(str(exc))
        violations = self.rules.check_pull_request(
            head,
            base,
            body,
            commits=commits,
            check_commits=should_check,
        )
        return PullRequestReport(violations=violations, errors=errors)


class PrLintCli:
    """Argument parsing and process exit mapping for the PR lint entry point."""

    def parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(description="Sagittarius Git Flow pull request lint")
        parser.add_argument("--head", help="PR head branch (default: HEAD_BRANCH env)")
        parser.add_argument("--base", help="PR base branch (default: BASE_BRANCH env)")
        parser.add_argument("--range", help="explicit git commit range override (e.g. origin/develop..HEAD)")
        parser.add_argument("--root", help="repository root override (default: git toplevel from cwd)")
        parser.add_argument("--body", help="PR body override (default: PR_BODY env)")
        return parser

    def execute(self, argv: list[str] | None = None) -> int:
        args = self.parser().parse_args(argv)
        head = args.head if args.head is not None else os.environ.get("HEAD_BRANCH", "")
        base = args.base if args.base is not None else os.environ.get("BASE_BRANCH", "")
        body = args.body if args.body is not None else os.environ.get("PR_BODY", "")
        if not head or not base:
            print("git-flow lint: --head and --base (or HEAD_BRANCH/BASE_BRANCH env) are required", file=sys.stderr)
            return 2
        if head.startswith("-") or base.startswith("-"):
            print("git-flow lint: branch names must not start with '-'", file=sys.stderr)
            return 2

        try:
            config = FlowConfigParser().from_file(CONFIG_PATH)
        except (OSError, ValueError) as exc:
            print(f"git-flow lint: cannot load bundled gitflow.toml at {CONFIG_PATH}: {exc}", file=sys.stderr)
            return 2

        git = GitFlowQuery(Path(args.root).resolve() if args.root else Path.cwd())
        try:
            top = git.top_level()
        except GitQueryError as exc:
            print(f"git-flow lint: {exc}", file=sys.stderr)
            return 2
        if top is None:
            print("git-flow lint: cannot resolve git toplevel; run inside the checkout or pass --root", file=sys.stderr)
            return 2

        report = PullRequestLint(FlowRules(config), GitFlowQuery(top)).check(
            head, base, body, rev_range=args.range
        )
        for error in report.errors:
            print(f"git-flow lint: {error}", file=sys.stderr)
        for violation in report.violations:
            print(f"ERROR: {violation.format()}", file=sys.stderr)
        code = report.exit_code()
        if code == 0:
            print("git-flow lint: OK")
        else:
            print(f"git-flow lint: failed (exit {code})", file=sys.stderr)
        return code


def main(argv: list[str] | None = None) -> int:
    return PrLintCli().execute(argv)


if __name__ == "__main__":
    sys.exit(main())

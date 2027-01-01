#!/usr/bin/env python3
"""CI issue/branch lifecycle entry running on GitHub Actions or locally via gh CLI.

Loads gitflow.toml from the same directory as this script. In GitHub Actions it
reads EVENT_NAME, PR_NUMBER, ISSUE_NUMBER, DELETED_REF, DELETED_REF_TYPE and
GITHUB_REPOSITORY from os.environ; explicit CLI flags override environment input.
gh subprocesses inherit os.environ (including GH_TOKEN) and receive list argv only.
Exit codes: 0 success, 1 partial close/restore failure or aborted fail-closed read,
2 usage/config/repository resolution error.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from urllib.parse import quote

from flowrules import FlowConfigParser, FlowRules
from lifecycle_core import BranchLifecycle
from pr_lint import GitFlowQuery, GitQueryError

CONFIG_PATH = Path(__file__).resolve().parent / "gitflow.toml"
PR_FIELDS = "number,state,mergedAt,headRefName,headRefOid,baseRefName,body,isCrossRepository"


class GhGateway:
    """GitHub CLI adapter inheriting GH_TOKEN from the process environment."""

    def __init__(self, cwd: Path, repo: str | None) -> None:
        self.cwd = cwd
        self.repo = repo

    def gh(self, *args: str) -> CompletedProcess[str]:
        try:
            return subprocess.run(
                ["gh", *args],
                cwd=self.cwd,
                text=True,
                capture_output=True,
                timeout=120,
            )
        except TimeoutExpired:
            return CompletedProcess(["gh", *args], 124, "", "gh command timed out after 120s")
        except OSError as exc:
            return CompletedProcess(["gh", *args], 127, "", str(exc))

    def repo_name(self) -> str:
        if self.repo:
            return self.repo
        result = self.gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner")
        if result.returncode != 0:
            raise SystemExit(f"cannot determine repository: {result.stderr.strip()}")
        self.repo = result.stdout.strip()
        return self.repo

    def pr_list(self, *extra: str, error_context: str) -> list[dict]:
        result = self.gh("pr", "list", "--repo", self.repo_name(), "--json", PR_FIELDS, *extra)
        if result.returncode != 0:
            raise SystemExit(f"cannot list PRs ({error_context}), aborting: {result.stderr.strip()}")
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"invalid PR list JSON ({error_context}), aborting: {exc}") from exc
        if not isinstance(data, list):
            raise SystemExit(f"unexpected non-list PR list response ({error_context}), aborting")
        return data

    def pr(self, number: int) -> dict | None:
        result = self.gh("pr", "view", str(number), "--repo", self.repo_name(), "--json", PR_FIELDS)
        if result.returncode != 0:
            print(f"warning: cannot read PR #{number}: {result.stderr.strip()}", file=sys.stderr)
            return None
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def closed_prs(self, limit: int = 1000) -> list[dict]:
        data = self.pr_list("--state", "all", "--limit", str(limit), error_context="closed")
        return [pr for pr in data if pr.get("state") != "OPEN"]

    def open_prs(self) -> list[dict]:
        return self.pr_list("--state", "open", "--limit", "500", error_context="open")

    def prs_for_head(self, branch: str, limit: int = 100) -> list[dict]:
        return self.pr_list("--head", branch, "--state", "all", "--limit", str(limit), error_context=branch)

    def issue_state(self, number: int) -> str | None:
        result = self.gh(
            "issue", "view", str(number), "--repo", self.repo_name(), "--json", "state", "--jq", ".state"
        )
        if result.returncode != 0:
            return None
        state = result.stdout.strip()
        return state if state in ("OPEN", "CLOSED") else None

    def close_issue(self, number: int, comment: str) -> bool:
        result = self.gh("issue", "close", str(number), "--repo", self.repo_name(), "--comment", comment)
        if result.returncode != 0:
            print(f"warning: failed to close #{number}: {result.stderr.strip()}", file=sys.stderr)
            return False
        return True

    def issue_has_marker(self, number: int, marker: str) -> bool:
        result = self.gh(
            "api", f"repos/{self.repo_name()}/issues/{number}/comments?per_page=100", "--jq", ".[].body"
        )
        if result.returncode != 0:
            return False
        return marker in result.stdout

    def comment_issue(self, number: int, body: str) -> None:
        self.gh("issue", "comment", str(number), "--repo", self.repo_name(), "--body", body)

    def branch_exists(self, branch: str) -> bool:
        encoded = quote(branch, safe="")
        result = self.gh("api", f"repos/{self.repo_name()}/branches/{encoded}", "--jq", ".name")
        return result.returncode == 0

    def branch_tip(self, branch: str) -> str | None:
        encoded = quote(branch, safe="")
        result = self.gh("api", f"repos/{self.repo_name()}/commits/{encoded}", "--jq", ".sha")
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return result.stdout.strip()

    def list_remote_branches(self) -> list[str]:
        result = self.gh(
            "api", f"repos/{self.repo_name()}/branches?per_page=100", "--paginate", "--jq", ".[].name"
        )
        if result.returncode != 0:
            raise SystemExit(f"cannot list remote branches, aborting: {result.stderr.strip()}")
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def restore_branch(self, branch: str, sha: str) -> bool:
        result = self.gh(
            "api", "-X", "POST", f"repos/{self.repo_name()}/git/refs",
            "-f", f"ref=refs/heads/{branch}", "-f", f"sha={sha}",
        )
        return result.returncode == 0

    def delete_branch(self, branch: str) -> CompletedProcess[str]:
        encoded = quote(branch, safe="")
        return self.gh("api", "-X", "DELETE", f"repos/{self.repo_name()}/git/refs/heads/{encoded}")


class LifecycleCli:
    """CLI flag and GitHub event environment dispatch for lifecycle runs."""

    def parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(description="Close linked issues and clean up short-lived branches")
        source = parser.add_mutually_exclusive_group(required=False)
        source.add_argument("--pr", type=int, help="closed or merged pull request number")
        source.add_argument("--issue", type=int, help="closed issue number")
        source.add_argument("--deleted-ref", help="branch name that was just deleted on GitHub")
        source.add_argument("--sweep", action="store_true", help="run full hourly/manual sweep")
        parser.add_argument("--repo", help="OWNER/REPO (default: GITHUB_REPOSITORY env or gh repo view)")
        parser.add_argument("--root", help="repository root (default: git toplevel from cwd)")
        parser.add_argument("--dry-run", action="store_true", help="print actions without mutating GitHub")
        return parser

    def finish(self, lifecycle: BranchLifecycle) -> int:
        return 1 if (lifecycle.failed_closes or lifecycle.failed_restores) else 0

    def env_number(self, key: str) -> int | None:
        raw = os.environ.get(key, "").strip()
        if not raw.isdigit():
            return None
        return int(raw)

    def run_from_environment(self, lifecycle: BranchLifecycle) -> int:
        event = os.environ.get("EVENT_NAME", "")
        if event == "pull_request":
            number = self.env_number("PR_NUMBER")
            if number is None:
                print("lifecycle: PR_NUMBER env must be a positive integer for pull_request", file=sys.stderr)
                return 2
            lifecycle.run_for_pr(number)
        elif event == "issues":
            number = self.env_number("ISSUE_NUMBER")
            if number is None:
                print("lifecycle: ISSUE_NUMBER env must be a positive integer for issues", file=sys.stderr)
                return 2
            lifecycle.run_for_issue(number)
        elif event == "delete":
            ref_type = os.environ.get("DELETED_REF_TYPE", "")
            deleted_ref = os.environ.get("DELETED_REF", "")
            if ref_type != "branch" or not deleted_ref:
                print(f"lifecycle: ignoring delete event for ref_type={ref_type!r}")
                return 0
            lifecycle.run_for_deleted_ref(deleted_ref)
        elif event in ("schedule", "workflow_dispatch"):
            lifecycle.run_sweep()
        else:
            print(
                f"lifecycle: unknown EVENT_NAME {event!r}; pass --pr/--issue/--deleted-ref/--sweep or a GitHub EVENT_NAME",
                file=sys.stderr,
            )
            return 2
        return self.finish(lifecycle)

    def execute(self, argv: list[str] | None = None) -> int:
        args = self.parser().parse_args(argv)
        try:
            config = FlowConfigParser().from_file(CONFIG_PATH)
        except (OSError, ValueError) as exc:
            print(f"lifecycle: cannot load bundled gitflow.toml at {CONFIG_PATH}: {exc}", file=sys.stderr)
            return 2

        start = Path(args.root).resolve() if args.root else Path.cwd()
        try:
            top = GitFlowQuery(start).top_level()
        except GitQueryError as exc:
            print(f"lifecycle: {exc}", file=sys.stderr)
            return 2
        if top is None:
            print("lifecycle: cannot resolve git toplevel; run inside the repo or pass --root", file=sys.stderr)
            return 2

        repo = args.repo if args.repo is not None else (os.environ.get("GITHUB_REPOSITORY") or None)
        gateway = GhGateway(top, repo)
        lifecycle = BranchLifecycle(gateway, FlowRules(config), dry_run=args.dry_run)

        try:
            if args.pr is not None:
                lifecycle.run_for_pr(args.pr)
            elif args.issue is not None:
                lifecycle.run_for_issue(args.issue)
            elif args.deleted_ref is not None:
                if args.deleted_ref.startswith("-"):
                    print("lifecycle: --deleted-ref must not start with '-'", file=sys.stderr)
                    return 2
                lifecycle.run_for_deleted_ref(args.deleted_ref)
            elif args.sweep:
                lifecycle.run_sweep()
            else:
                return self.run_from_environment(lifecycle)
        except SystemExit as exc:
            if exc.code not in (None, 0):
                print(f"lifecycle: {exc.code}", file=sys.stderr)
                return 1
        return self.finish(lifecycle)


def main(argv: list[str] | None = None) -> int:
    return LifecycleCli().execute(argv)


if __name__ == "__main__":
    sys.exit(main())

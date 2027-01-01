"""Issue-driven branch lifecycle domain orchestration over a LifecycleGateway port."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from subprocess import CompletedProcess
from typing import Protocol

from flowrules import FlowRules

URL_REF = re.compile(
    r"^https?://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(?P<number>\d+)$"
)
SHORT_REF = re.compile(
    r"^(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(?P<number>\d+)$"
)


@dataclass(frozen=True)
class IssueRef:
    repo: str
    number: int


@dataclass
class LifecycleReport:
    closed_issues: list[int] = field(default_factory=list)
    deleted_branches: list[str] = field(default_factory=list)
    restored_branches: list[str] = field(default_factory=list)


class LifecycleGateway(Protocol):
    """External GitHub queries and mutations required by branch lifecycle rules."""

    def repo_name(self) -> str: ...

    def pr(self, number: int) -> dict | None: ...

    def closed_prs(self, limit: int = 1000) -> list[dict]: ...

    def open_prs(self) -> list[dict]: ...

    def prs_for_head(self, branch: str, limit: int = 100) -> list[dict]: ...

    def issue_state(self, number: int) -> str | None: ...

    def close_issue(self, number: int, comment: str) -> bool: ...

    def issue_has_marker(self, number: int, marker: str) -> bool: ...

    def comment_issue(self, number: int, body: str) -> None: ...

    def branch_exists(self, branch: str) -> bool: ...

    def branch_tip(self, branch: str) -> str | None: ...

    def list_remote_branches(self) -> list[str]: ...

    def restore_branch(self, branch: str, sha: str) -> bool: ...

    def delete_branch(self, branch: str) -> CompletedProcess[str]: ...


class RefFinder:
    """Extracts linked issue references from PR bodies and branch names."""

    def __init__(self, rules: FlowRules) -> None:
        self.rules = rules

    def from_body(self, body: str) -> list[IssueRef]:
        refs: list[IssueRef] = []
        for raw in self.rules.closing_issue_refs(body):
            ref = self.parse(raw)
            if ref is not None and ref not in refs:
                refs.append(ref)
        return refs

    def from_branch(self, branch: str) -> list[int]:
        return self.rules.issue_numbers_for_branch(branch)

    def parse(self, ref: str) -> IssueRef | None:
        url = URL_REF.match(ref)
        if url:
            return IssueRef(url.group("repo"), int(url.group("number")))
        short = SHORT_REF.match(ref)
        if short:
            return IssueRef(short.group("repo") or "", int(short.group("number")))
        return None


class BranchLifecycle:
    """Closes linked issues, cleans short-lived branches, and restores manual deletions."""

    def __init__(self, gateway: LifecycleGateway, rules: FlowRules, dry_run: bool = False) -> None:
        self.gateway = gateway
        self.rules = rules
        self.finder = RefFinder(rules)
        self.dry_run = dry_run
        self.report = LifecycleReport()
        self.issue_states: dict[int, str | None] = {}
        self.branch_tips: dict[str, str | None] = {}
        self.head_prs: dict[str, list[dict]] = {}
        self.failed_closes: list[int] = []
        self.failed_restores: list[str] = []

    def reset_cache(self) -> None:
        self.issue_states = {}
        self.branch_tips = {}
        self.head_prs = {}

    def prs_of_head(self, branch: str) -> list[dict]:
        if branch not in self.head_prs:
            self.head_prs[branch] = self.gateway.prs_for_head(branch)
        return self.head_prs[branch]

    def local_open_numbers(self, branch: str) -> list[int]:
        return [
            int(p["number"]) for p in self.prs_of_head(branch)
            if p.get("state") == "OPEN" and self.is_local_pr(p)
        ]

    def state_of(self, number: int) -> str | None:
        if number not in self.issue_states:
            self.issue_states[number] = self.gateway.issue_state(number)
        return self.issue_states[number]

    def tip_of(self, branch: str) -> str | None:
        if branch not in self.branch_tips:
            self.branch_tips[branch] = self.gateway.branch_tip(branch)
        return self.branch_tips[branch]

    def is_local_pr(self, pr: dict) -> bool:
        return not pr.get("isCrossRepository", False)

    def local_issue_numbers(self, refs: list[IssueRef]) -> set[int]:
        repo = self.gateway.repo_name().lower()
        numbers: set[int] = set()
        for ref in refs:
            if ref.repo and ref.repo.lower() != repo:
                print(f"skip #{ref.number}: belongs to {ref.repo}, not {self.gateway.repo_name()}")
                continue
            numbers.add(ref.number)
        return numbers

    def close_issue_number(self, number: int, comment: str) -> bool:
        state = self.state_of(number)
        if state is None or state == "CLOSED":
            return False
        if self.dry_run:
            print(f"[dry-run] would close issue #{number}")
            return False
        if self.gateway.close_issue(number, comment):
            self.issue_states[number] = "CLOSED"
            if number not in self.report.closed_issues:
                self.report.closed_issues.append(number)
            print(f"closed issue #{number}")
            return True
        if number not in self.failed_closes:
            self.failed_closes.append(number)
        return False

    def close_linked_issues(self, pr: dict) -> set[int]:
        numbers = self.local_issue_numbers(self.finder.from_body(pr.get("body") or ""))
        if not pr.get("mergedAt"):
            print(f"PR #{pr['number']} was closed without merging; linked issues are left open")
            return set()
        for number in sorted(numbers):
            comment = f"Closed automatically: linked pull request #{pr['number']} was merged."
            self.close_issue_number(number, comment)
        return numbers

    def close_merged_pr_issues(self, closed_prs: list[dict], remote_branches: list[str]) -> None:
        present = set(remote_branches)
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        for pr in closed_prs:
            if not pr.get("mergedAt") or not self.is_local_pr(pr):
                continue
            try:
                merged_at = datetime.fromisoformat(str(pr["mergedAt"]).replace("Z", "+00:00"))
            except ValueError:
                continue
            if merged_at < cutoff:
                continue
            head = pr.get("headRefName") or ""
            if head not in present or pr.get("headRefOid") != self.tip_of(head):
                continue
            numbers = self.local_issue_numbers(self.finder.from_body(pr.get("body") or ""))
            for number in sorted(numbers):
                comment = f"Closed automatically: linked pull request #{pr['number']} was merged."
                self.close_issue_number(number, comment)

    def issues_for_branch(
        self, branch: str, check_tip: bool = True, expected_sha: str | None = None
    ) -> set[int]:
        numbers = set(self.finder.from_branch(branch))
        candidates = [
            pr for pr in self.prs_of_head(branch)
            if pr.get("headRefName") == branch and self.is_local_pr(pr)
        ]
        non_open = [pr for pr in candidates if pr.get("state") != "OPEN"]
        target_sha = expected_sha if expected_sha is not None else (
            self.tip_of(branch) if non_open else None
        )
        if check_tip and non_open and not target_sha:
            raise SystemExit(f"cannot read tip of branch {branch}, aborting before any branch deletion")
        for pr in candidates:
            if check_tip and pr.get("state") != "OPEN" and (not target_sha or pr.get("headRefOid") != target_sha):
                continue
            numbers |= self.local_issue_numbers(self.finder.from_body(pr.get("body") or ""))
        return numbers

    def cleanup_branch(self, branch: str) -> None:
        if not self.rules.is_short_lived(branch):
            print(f"skip branch {branch}: not a short-lived branch")
            return
        if not self.gateway.branch_exists(branch):
            print(f"skip branch {branch}: already deleted")
            return
        open_numbers = self.local_open_numbers(branch)
        if open_numbers:
            print(f"keep branch {branch}: still used by open PR(s) {open_numbers}")
            return
        linked = self.issues_for_branch(branch)
        if not linked:
            print(f"keep branch {branch}: no linked issue found")
            return
        open_issues = [n for n in sorted(linked) if self.state_of(n) != "CLOSED"]
        if open_issues:
            print(f"keep branch {branch}: linked issue(s) still open: {open_issues}")
            return
        if self.dry_run:
            print(f"[dry-run] would delete branch {branch} (issues {sorted(linked)} closed)")
            return
        result = self.gateway.delete_branch(branch)
        if result.returncode != 0:
            print(f"warning: failed to delete branch {branch}: {result.stderr.strip()}", file=sys.stderr)
            return
        self.report.deleted_branches.append(branch)
        print(f"deleted branch {branch}")
        for number in sorted(linked):
            marker = f"<!-- branch-lifecycle:deleted:{branch} -->"
            if not self.gateway.issue_has_marker(number, marker):
                self.gateway.comment_issue(
                    number,
                    f"{marker}\nShort-lived branch `{branch}` was deleted automatically because its linked issue(s) are closed.",
                )

    def run_for_pr(self, pr_number: int) -> LifecycleReport:
        self.reset_cache()
        pr = self.gateway.pr(pr_number)
        if pr is None:
            return self.report
        if pr.get("state") not in ("CLOSED", "MERGED"):
            print(f"PR #{pr_number} is {pr.get('state')}; lifecycle cleanup runs on closed or merged PRs")
            return self.report
        focus_issues = self.close_linked_issues(pr)
        head = pr.get("headRefName") or ""
        if self.rules.is_short_lived(head):
            self.cleanup_branch(head)
        if focus_issues:
            for branch in self.gateway.list_remote_branches():
                if branch == head or not self.rules.is_short_lived(branch):
                    continue
                if self.issues_for_branch(branch) & focus_issues:
                    self.cleanup_branch(branch)
        return self.report

    def run_for_issue(self, issue_number: int) -> LifecycleReport:
        self.reset_cache()
        if self.state_of(issue_number) != "CLOSED":
            print(f"issue #{issue_number} is {self.issue_states.get(issue_number)}; nothing to clean")
            return self.report
        return self.run_sweep(focus={issue_number}, fresh=False)

    def run_sweep(self, focus: set[int] | None = None, fresh: bool = True) -> LifecycleReport:
        if fresh:
            self.reset_cache()
        remote_branches = self.gateway.list_remote_branches()
        self.close_merged_pr_issues(self.gateway.closed_prs(), remote_branches)
        if focus is None:
            self.restore_missing_open_pr_branches(remote_branches)
        candidates = [branch for branch in remote_branches if self.rules.is_short_lived(branch)]
        for branch in sorted(candidates):
            if focus is not None and not (self.issues_for_branch(branch) & focus):
                continue
            self.cleanup_branch(branch)
        return self.report

    def restore_missing_open_pr_branches(self, remote_branches: list[str]) -> None:
        present = set(remote_branches)
        seen: set[str] = set()
        for pr in self.gateway.open_prs():
            if not self.is_local_pr(pr):
                continue
            head = pr.get("headRefName") or ""
            if not head or head in present or head in seen or not self.rules.is_short_lived(head):
                continue
            seen.add(head)
            self.run_for_deleted_ref(head)

    def run_for_deleted_ref(self, branch: str) -> LifecycleReport:
        self.reset_cache()
        if not self.rules.is_short_lived(branch):
            print(f"deleted ref {branch} is not a short-lived branch; ignoring")
            return self.report
        prs = self.prs_of_head(branch)
        local_open = sorted(
            (p for p in prs if p.get("state") == "OPEN" and self.is_local_pr(p)),
            key=lambda p: int(p.get("number") or 0),
            reverse=True,
        )
        sha = next((p.get("headRefOid") for p in local_open if p.get("headRefOid")), None)
        if not sha:
            local_prs = sorted(
                (
                    p for p in prs
                    if p.get("headRefName") == branch and p.get("headRefOid") and self.is_local_pr(p)
                ),
                key=lambda p: int(p.get("number") or 0),
                reverse=True,
            )
            sha = next((p.get("headRefOid") for p in local_prs), None)
        linked = self.issues_for_branch(branch, check_tip=bool(sha), expected_sha=sha)
        if any(self.state_of(n) is None for n in linked):
            unknown = [n for n in sorted(linked) if self.state_of(n) is None]
            print(
                f"warning: issue state unknown for {unknown} on deleted branch {branch}; skipping restore",
                file=sys.stderr,
            )
            return self.report
        open_issues = [n for n in sorted(linked) if self.state_of(n) == "OPEN"]
        if not open_issues:
            print(f"deleted branch {branch} has no open linked issues ({sorted(linked)}); leaving it deleted")
            return self.report
        if not sha:
            print(
                f"deleted branch {branch} had open issues {open_issues} but no PR commit SHA is available; nothing to restore"
            )
            return self.report
        if self.dry_run:
            print(f"[dry-run] would restore branch {branch} at {sha}")
            return self.report
        if self.gateway.restore_branch(branch, sha):
            self.report.restored_branches.append(branch)
            print(f"restored manually deleted branch {branch} at {sha[:8]}")
            marker = f"<!-- branch-lifecycle:restored:{branch}:{sha[:12]} -->"
            for number in open_issues:
                if not self.gateway.issue_has_marker(number, marker):
                    self.gateway.comment_issue(
                        number,
                        f"{marker}\nShort-lived branch `{branch}` was manually deleted while this issue is still open, "
                        f"so it was restored automatically at `{sha[:12]}`. Branches are removed by closing their linked issue.",
                    )
        else:
            print(f"warning: failed to restore deleted branch {branch} at {sha[:8]}", file=sys.stderr)
            if branch not in self.failed_restores:
                self.failed_restores.append(branch)
        return self.report

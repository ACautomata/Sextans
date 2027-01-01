"""Pure Git Flow branch, pull request and commit rules for the self-contained CI runner."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCISSORS_PREFIX = "# ------------------------ >8 ------------------------"
MERGE_SUBJECT_PATTERN = r"^Merge (branch|pull request|remote-tracking branch|tag) "
REVERT_SUBJECT_PATTERN = r'^Revert ".*"$'


class FlowConfigError(ValueError):
    """Raised when bundled gitflow.toml cannot be parsed or validated."""


@dataclass(frozen=True)
class RuleViolation:
    code: str
    message: str
    hint: str

    def format(self) -> str:
        return f"{self.code} {self.message} (fix: {self.hint})"


@dataclass(frozen=True)
class BranchTypeRule:
    name: str
    pattern: str
    source: str | None
    target: str | None
    short_lived: bool
    hint: str


@dataclass(frozen=True)
class CommitRecord:
    sha: str
    message: str


@dataclass(frozen=True)
class FlowConfig:
    protected: tuple[str, ...]
    max_branch_length: int
    branch_types: tuple[BranchTypeRule, ...]
    commit_types: tuple[str, ...]
    scope_pattern: str
    max_header_length: int
    forbid_trailing_period: bool
    allow_merge_commits: bool
    allow_revert_commits: bool
    require_issue_link: bool
    issue_link_patterns: tuple[str, ...]
    closing_patterns: tuple[str, ...]
    sync_prs: tuple[tuple[str, str], ...]
    branch_issue_patterns: tuple[str, ...]
    worktree_local_patterns: tuple[str, ...]
    worktree_remote_hint: str


@dataclass(frozen=True)
class CompiledFlowPatterns:
    branch_types: tuple[tuple[BranchTypeRule, re.Pattern[str]], ...]
    worktrees: tuple[re.Pattern[str], ...]
    header: re.Pattern[str]
    loose_header: re.Pattern[str]
    scope: re.Pattern[str]
    merge: re.Pattern[str]
    revert: re.Pattern[str]
    issue_links: tuple[re.Pattern[str], ...]
    closing: tuple[re.Pattern[str], ...]
    branch_issues: tuple[re.Pattern[str], ...]


class FlowConfigParser:
    """Parses gitflow.toml mappings into validated FlowConfig objects."""

    def table(self, data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
        value = data.get(key)
        if not isinstance(value, Mapping):
            raise FlowConfigError(f"[{key}] section must be a table")
        return value

    def optional_table(self, data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
        value = data.get(key, {})
        if not isinstance(value, Mapping):
            raise FlowConfigError(f"[{key}] section must be a table")
        return value

    def string_list(self, data: Mapping[str, Any], key: str, label: str, required: bool = True) -> list[str]:
        if key not in data and not required:
            return []
        value = data.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise FlowConfigError(f"{label}.{key} must be a list of non-empty strings")
        return list(value)

    def positive_int(self, data: Mapping[str, Any], key: str, label: str) -> int:
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise FlowConfigError(f"{label}.{key} must be a positive integer")
        return value

    def bool_value(self, data: Mapping[str, Any], key: str, default: bool) -> bool:
        value = data.get(key, default)
        if not isinstance(value, bool):
            raise FlowConfigError(f"{key} must be a boolean")
        return value

    def compile_patterns(self, patterns: list[str], label: str, require_ref_group: bool = False) -> None:
        for raw in patterns:
            try:
                compiled = re.compile(raw)
            except re.error as exc:
                raise FlowConfigError(f"{label} invalid regex {raw!r}: {exc}") from exc
            if require_ref_group and "ref" not in compiled.groupindex:
                raise FlowConfigError(f"{label} regex {raw!r} must define named group 'ref'")

    def branch_types(self, raw_types: Any) -> tuple[BranchTypeRule, ...]:
        if not isinstance(raw_types, list) or not raw_types:
            raise FlowConfigError("branches.types must be a non-empty array of tables")
        rules: list[BranchTypeRule] = []
        for item in raw_types:
            if not isinstance(item, Mapping):
                raise FlowConfigError("each branches.types entry must be a table")
            pattern = item.get("pattern")
            name = item.get("name")
            hint = item.get("hint", name)
            if not isinstance(pattern, str) or not isinstance(name, str) or not isinstance(hint, str):
                raise FlowConfigError("branch type entries require string name, pattern and hint")
            self.compile_patterns([pattern], "branches.types.pattern")
            source = item.get("from")
            target = item.get("target")
            if (source is not None and not isinstance(source, str)) or (
                target is not None and not isinstance(target, str)
            ):
                raise FlowConfigError("branch type 'from' and 'target' must be strings when present")
            short_lived = item.get("short_lived", False)
            if not isinstance(short_lived, bool):
                raise FlowConfigError("branch type 'short_lived' must be a boolean")
            rules.append(BranchTypeRule(name, pattern, source, target, short_lived, hint))
        return tuple(rules)

    def sync_pairs(self, raw_sync: Any) -> tuple[tuple[str, str], ...]:
        if not isinstance(raw_sync, list):
            raise FlowConfigError("pull_request.sync_prs must be an array of tables")
        pairs: list[tuple[str, str]] = []
        for item in raw_sync:
            if (
                not isinstance(item, Mapping)
                or not isinstance(item.get("head"), str)
                or not isinstance(item.get("base"), str)
            ):
                raise FlowConfigError("each pull_request.sync_prs entry needs string head and base")
            pairs.append((item["head"], item["base"]))
        return tuple(pairs)

    def from_file(self, path: Path) -> FlowConfig:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        return self.parse(data)

    def parse(self, data: Mapping[str, Any]) -> FlowConfig:
        if not isinstance(data, Mapping):
            raise FlowConfigError("gitflow configuration must be a mapping")
        branches = self.table(data, "branches")
        commits = self.table(data, "commits")
        pr = self.table(data, "pull_request")
        lifecycle = self.table(data, "lifecycle")
        worktree = self.optional_table(data, "worktree")

        scope_pattern = commits.get("scope_pattern", "[a-z0-9][a-z0-9._/-]*")
        if not isinstance(scope_pattern, str):
            raise FlowConfigError("commits.scope_pattern must be a string")
        self.compile_patterns([scope_pattern], "commits.scope_pattern")

        issue_links = self.string_list(pr, "issue_link_patterns", "pull_request")
        closing = self.string_list(pr, "closing_patterns", "pull_request")
        branch_issues = self.string_list(lifecycle, "branch_issue_patterns", "lifecycle")
        self.compile_patterns(issue_links, "pull_request.issue_link_patterns")
        self.compile_patterns(closing, "pull_request.closing_patterns", require_ref_group=True)
        self.compile_patterns(branch_issues, "lifecycle.branch_issue_patterns", require_ref_group=True)

        worktree_patterns = self.string_list(worktree, "local_patterns", "worktree", required=False)
        if not worktree_patterns:
            worktree_patterns = ["^worktree-", "^worktree/"]
        self.compile_patterns(worktree_patterns, "worktree.local_patterns")

        remote_hint = worktree.get("remote_target_hint", "feature/issue-<N>-<slug>")
        if not isinstance(remote_hint, str) or not remote_hint:
            raise FlowConfigError("worktree.remote_target_hint must be a non-empty string")

        return FlowConfig(
            protected=tuple(self.string_list(branches, "protected", "branches")),
            max_branch_length=self.positive_int(branches, "max_length", "branches"),
            branch_types=self.branch_types(branches.get("types")),
            commit_types=tuple(self.string_list(commits, "types", "commits")),
            scope_pattern=scope_pattern,
            max_header_length=self.positive_int(commits, "max_header_length", "commits"),
            forbid_trailing_period=self.bool_value(commits, "forbid_trailing_period", True),
            allow_merge_commits=self.bool_value(commits, "allow_merge_commits", True),
            allow_revert_commits=self.bool_value(commits, "allow_revert_commits", True),
            require_issue_link=self.bool_value(pr, "require_issue_link", True),
            issue_link_patterns=tuple(issue_links),
            closing_patterns=tuple(closing),
            sync_prs=self.sync_pairs(pr.get("sync_prs", [{"head": "main", "base": "develop"}])),
            branch_issue_patterns=tuple(branch_issues),
            worktree_local_patterns=tuple(worktree_patterns),
            worktree_remote_hint=remote_hint,
        )


class FlowRules:
    """Domain policy for PR lint and branch lifecycle predicates."""

    def __init__(self, config: FlowConfig) -> None:
        self.config = config
        types = "|".join(re.escape(t) for t in config.commit_types)
        self.patterns = CompiledFlowPatterns(
            branch_types=tuple(
                (rule, re.compile(rule.pattern)) for rule in config.branch_types
            ),
            worktrees=tuple(re.compile(p) for p in config.worktree_local_patterns),
            header=re.compile(
                rf"^(?P<type>{types})(?:\((?P<scope>{config.scope_pattern})\))?"
                rf"(?P<breaking>!)?: (?P<description>\S.*)$"
            ),
            loose_header=re.compile(
                r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<breaking>!)?: (?P<description>\S.*)$"
            ),
            scope=re.compile(config.scope_pattern),
            merge=re.compile(MERGE_SUBJECT_PATTERN),
            revert=re.compile(REVERT_SUBJECT_PATTERN),
            issue_links=tuple(re.compile(p) for p in config.issue_link_patterns),
            closing=tuple(re.compile(p) for p in config.closing_patterns),
            branch_issues=tuple(re.compile(p) for p in config.branch_issue_patterns),
        )

    def short_name(self, name: str) -> str:
        return name.removeprefix("refs/heads/")

    def is_protected(self, name: str) -> bool:
        return self.short_name(name) in self.config.protected

    def is_worktree_branch(self, name: str) -> bool:
        short = self.short_name(name)
        if self.is_protected(short):
            return False
        return any(p.search(short) for p in self.patterns.worktrees)

    def branch_type(self, name: str) -> BranchTypeRule | None:
        short = self.short_name(name)
        for rule, compiled in self.patterns.branch_types:
            if compiled.fullmatch(short):
                return rule
        return None

    def is_short_lived(self, name: str) -> bool:
        if self.is_protected(name):
            return False
        rule = self.branch_type(name)
        return bool(rule and rule.short_lived)

    def branch_hints(self) -> str:
        return "; ".join(rule.hint for rule in self.config.branch_types)

    def example_branch_suggestion(self) -> str:
        return "feature/issue-<N>-<slug> (e.g. feature/issue-42-add-login or feature/add-login)"

    def is_sync_pr(self, head: str, base: str) -> bool:
        h = self.short_name(head)
        b = self.short_name(base)
        return any(h == pair_head and b == pair_base for pair_head, pair_base in self.config.sync_prs)

    def check_remote_branch_name(self, name: str) -> list[RuleViolation]:
        short = self.short_name(name)
        if self.is_protected(short):
            return [
                RuleViolation(
                    "GF105",
                    f'"{short}" is a protected branch and cannot be pushed or targeted directly',
                    "push a feature branch and open a pull request into develop instead",
                )
            ]
        if self.is_worktree_branch(short):
            target = self.config.worktree_remote_hint
            return [
                RuleViolation(
                    "GF501",
                    f'worktree branch "{short}" cannot be used as a remote branch name',
                    f"push HEAD to a Git Flow branch instead: git push origin HEAD:refs/heads/{target} "
                    f"and open the PR with --head <compliant branch>",
                )
            ]
        rule = self.branch_type(short)
        if rule is None:
            return [
                RuleViolation(
                    "GF102",
                    f'branch "{short}" is not a Git Flow branch name; expected one of: '
                    f"{', '.join(self.config.protected)}, {self.branch_hints()}",
                    f"rename or create a compliant branch, e.g. {self.example_branch_suggestion()}",
                )
            ]
        if len(short) > self.config.max_branch_length:
            return [
                RuleViolation(
                    "GF103",
                    f'branch "{short}" is {len(short)} characters, limit is {self.config.max_branch_length}',
                    "shorten the branch slug while keeping the type prefix",
                )
            ]
        return []

    def check_target(self, head: str, base: str) -> list[RuleViolation]:
        h = self.short_name(head)
        b = self.short_name(base)
        if self.is_sync_pr(h, b):
            return []
        if self.is_worktree_branch(h):
            target = self.config.worktree_remote_hint
            return [
                RuleViolation(
                    "GF501",
                    f'worktree branch "{h}" cannot be a pull request head branch',
                    f"push it to a Git Flow remote branch first and open the PR with --head {target}",
                )
            ]
        if self.is_protected(h):
            return [
                RuleViolation(
                    "GF104",
                    f'protected branch "{h}" may only be PR head for a configured sync PR '
                    f'(e.g. main -> develop), not base "{b}"',
                    "open a feature/release/hotfix PR with an allowed base instead",
                )
            ]
        rule = self.branch_type(h)
        if rule is None:
            return [
                RuleViolation(
                    "GF102",
                    f'pull request head "{h}" is not a Git Flow branch name',
                    f"use one of: {self.branch_hints()}",
                )
            ]
        if rule.target and b != rule.target:
            return [
                RuleViolation(
                    "GF104",
                    f'"{rule.name}" branches must target "{rule.target}", not "{b}"',
                    f"open the PR against {rule.target}: gh pr create --base {rule.target} --head {h} "
                    "--title ... --body 'Closes #<N>'",
                )
            ]
        return []

    def check_issue_link(self, body: str) -> list[RuleViolation]:
        if not self.config.require_issue_link:
            return []
        text = body or ""
        if any(p.search(text) for p in self.patterns.issue_links):
            return []
        return [
            RuleViolation(
                "GF401",
                "pull request description must link an issue "
                "(e.g. `Closes #12`, `Fixes owner/repo#12`, or a full GitHub issue URL)",
                "add a closing reference such as `Closes #<issue-number>` (or "
                "`Refs https://github.com/<owner>/<repo>/issues/<N>` for a main->develop sync PR) "
                "to the PR body",
            )
        ]

    def commit_pattern_hint(self) -> str:
        return (
            f"<type>(<scope>): <description> (types: {', '.join(self.config.commit_types)}; "
            f"scope pattern: {self.config.scope_pattern}; max header length {self.config.max_header_length}; "
            "no trailing period, e.g. feat(gitflow): add branch rule model)"
        )

    def clean_message_lines(self, message: str) -> list[str]:
        kept: list[str] = []
        for line in message.splitlines():
            if line.startswith(SCISSORS_PREFIX):
                break
            if line.startswith("#"):
                continue
            kept.append(line)
        while kept and not kept[-1].strip():
            kept.pop()
        return kept

    def check_message(self, message: str) -> list[RuleViolation]:
        kept = self.clean_message_lines(message)
        if not kept:
            return [
                RuleViolation(
                    "GF205",
                    "commit message is empty",
                    "write a Conventional Commits message: " + self.commit_pattern_hint(),
                )
            ]
        header = kept[0]
        violations: list[RuleViolation] = []
        if header != header.strip():
            violations.append(
                RuleViolation(
                    "GF205",
                    "commit header must not have leading or trailing whitespace",
                    "remove leading/trailing spaces from the first line of the commit message",
                )
            )
        if (self.config.allow_merge_commits and self.patterns.merge.match(header)) or (
            self.config.allow_revert_commits and self.patterns.revert.match(header)
        ):
            return violations

        if len(header) > self.config.max_header_length:
            violations.append(
                RuleViolation(
                    "GF203",
                    f"commit header is {len(header)} characters, limit is {self.config.max_header_length}: {header!r}",
                    f"shorten the subject line to at most {self.config.max_header_length} characters",
                )
            )
        loose = self.patterns.loose_header.fullmatch(header)
        full = self.patterns.header.fullmatch(header)
        if full is None:
            if (
                loose is not None
                and loose.group("scope") is not None
                and self.patterns.scope.fullmatch(loose.group("scope")) is None
            ):
                violations.append(
                    RuleViolation(
                        "GF202",
                        f"commit scope {loose.group('scope')!r} does not match {self.config.scope_pattern}: {header!r}",
                        f"use a lowercase scope matching {self.config.scope_pattern}",
                    )
                )
            else:
                violations.append(
                    RuleViolation(
                        "GF201",
                        "commit header does not follow Conventional Commits "
                        f"`<type>(<scope>): <description>` (types: {', '.join(self.config.commit_types)}): {header!r}",
                        self.commit_pattern_hint(),
                    )
                )
        elif self.config.forbid_trailing_period and full.group("description").endswith("."):
            violations.append(
                RuleViolation(
                    "GF204",
                    f"commit description must not end with a period: {header!r}",
                    "remove the trailing '.' from the commit subject",
                )
            )
        if len(kept) > 1 and kept[1].strip() != "":
            violations.append(
                RuleViolation(
                    "GF205",
                    "the second line of a commit message must be blank "
                    "(separate the header from the body with an empty line)",
                    "insert a blank line after the subject before the commit body",
                )
            )
        return violations

    def check_messages(self, records: list[CommitRecord]) -> list[RuleViolation]:
        violations: list[RuleViolation] = []
        for record in records:
            short = record.sha[:8] if record.sha else "unknown"
            for item in self.check_message(record.message):
                violations.append(
                    RuleViolation(item.code, f"commit {short}: {item.message}", item.hint)
                )
        return violations

    def dedupe_by_code(self, violations: list[RuleViolation]) -> list[RuleViolation]:
        seen: set[str] = set()
        result: list[RuleViolation] = []
        for item in violations:
            if item.code not in seen:
                seen.add(item.code)
                result.append(item)
        return result

    def check_pull_request(
        self,
        head: str,
        base: str,
        body: str,
        commits: list[CommitRecord] | None = None,
        check_commits: bool = True,
    ) -> list[RuleViolation]:
        violations = self.check_issue_link(body)
        if self.is_sync_pr(head, base):
            return violations
        branch_flow = self.dedupe_by_code(
            self.check_remote_branch_name(head) + self.check_target(head, base)
        )
        violations.extend(branch_flow)
        if check_commits and commits is not None:
            violations.extend(self.check_messages(commits))
        return violations

    def issue_numbers_for_branch(self, branch: str) -> list[int]:
        short = self.short_name(branch)
        numbers: list[int] = []
        for pattern in self.patterns.branch_issues:
            for match in pattern.finditer(short):
                value = int(match.group("ref"))
                if value not in numbers:
                    numbers.append(value)
        return numbers

    def closing_issue_refs(self, body: str) -> list[str]:
        refs: list[str] = []
        for pattern in self.patterns.closing:
            for match in pattern.finditer(body or ""):
                ref = match.group("ref")
                if ref not in refs:
                    refs.append(ref)
        return refs

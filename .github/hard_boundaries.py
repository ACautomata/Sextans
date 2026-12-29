#!/usr/bin/env python3
"""Deterministic PreToolUse hard boundaries for agent worktrees and file writes.

Rule 1: implementer/feature subagents spawned via the Agent tool must pass native
`isolation="worktree"`. Merger subagents may run directly in the integration
worktree (without isolation), and read-only Explore/plan/review subagents are not
forced into worktrees.

Rule 2: writes from file tools (Write, Edit, MultiEdit, NotebookEdit) and feasible
shell write operations (redirections, tee, cp/mv/rm/mkdir/touch, sed -i, perl -i,
dd of=, ln, install, chmod/chown, git worktree add / clone destinations, curl -o,
wget -O) must resolve (via realpath, after symlinks) into one of the allowed roots:
current git checkout and git common dir, all linked worktrees (`git worktree list`),
`CLAUDE_PROJECT_DIR`, and system tmp (`/tmp`, `/private/tmp`, `/var/tmp`, `TMPDIR`,
...). All other write destinations are denied.

The hook never returns `permissionDecision: "allow"`: allowed calls exit 0 with
empty stdout so normal permission rules (`permissions.deny` / `ask` / `allow`) and
auto mode classifier review continue unchanged. Denials emit the official
`hookSpecificOutput.permissionDecision = "deny"` JSON on stdout with exit code 0;
parse/runtime errors fail closed with a deny JSON.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class HookDecision:
    allowed: bool
    reason: str = ""


class AgentIsolationPolicy:
    MERGER_SUBAGENT_TYPES = frozenset({"merger", "mergers"})
    READONLY_SUBAGENT_TYPES = frozenset(
        {
            "explore",
            "explorer",
            "plan",
            "claude-code-guide",
            "statusline-setup",
            "review",
            "reviewer",
            "code-reviewer",
            "security-reviewer",
            "judge",
            "researcher",
        }
    )
    IMPLEMENTER_SUBAGENT_TYPES = frozenset(
        {
            "feature",
            "refactoring",
            "refactor",
            "bug-fix",
            "bugfix",
            "perf-issue",
            "perf",
            "implementer",
            "implement",
            "implementation",
            "coder",
            "coding",
            "swarm-worker",
            "swarm",
        }
    )
    READONLY_NAME_TOKENS = frozenset(
        {"explore", "explorer", "review", "reviewer", "judge", "readonly", "plan"}
    )
    IMPLEMENTER_NAME_TOKENS = frozenset(
        {
            "implementer",
            "implement",
            "impl",
            "feature",
            "refactor",
            "refactoring",
            "bugfix",
            "coder",
        }
    )
    MERGER_DESC_RE = re.compile(r"\bmerger\b")
    READONLY_DESC_RE = re.compile(r"^\s*(?:review|code review|explore|audit|summarize)\b")
    IMPLEMENTER_DESC_RE = re.compile(r"\bimplement(?:er|ation|ing)?\b")

    def name_tokens(self, name: str) -> list[str]:
        return [token for token in re.split(r"[^a-z0-9]+", name.lower()) if token]

    def has_keyword_token(self, tokens: list[str], keywords: frozenset[str]) -> bool:
        for token in tokens:
            stem = token.rstrip("0123456789") or token
            if token in keywords or stem in keywords:
                return True
        return False

    def classify_role(self, tool_input: dict[str, Any]) -> str:
        subagent_type = str(tool_input.get("subagent_type") or "").strip().lower()
        name = str(tool_input.get("name") or "").strip().lower()
        description = str(tool_input.get("description") or "").strip().lower()
        tokens = self.name_tokens(name)

        if subagent_type in self.MERGER_SUBAGENT_TYPES:
            return "merger"
        if self.has_keyword_token(tokens, frozenset({"merger", "mergers"})):
            return "merger"
        if self.MERGER_DESC_RE.search(description):
            return "merger"

        if subagent_type in self.READONLY_SUBAGENT_TYPES:
            return "readonly"
        if self.has_keyword_token(tokens, self.READONLY_NAME_TOKENS):
            return "readonly"
        if self.READONLY_DESC_RE.search(description):
            return "readonly"

        if subagent_type in self.IMPLEMENTER_SUBAGENT_TYPES:
            return "implementer"
        if self.has_keyword_token(tokens, self.IMPLEMENTER_NAME_TOKENS):
            return "implementer"
        if self.IMPLEMENTER_DESC_RE.search(description):
            return "implementer"
        if "实现" in description and any(
            word in description for word in ("feature", "功能", "模块", "代理", "issue")
        ):
            return "implementer"
        return "other"

    def evaluate(self, tool_input: Any) -> HookDecision:
        if not isinstance(tool_input, dict):
            return HookDecision(False, "Agent tool_input must be an object.")
        if self.classify_role(tool_input) != "implementer":
            return HookDecision(True)
        isolation = str(tool_input.get("isolation") or "").strip().lower()
        if isolation == "worktree":
            return HookDecision(True)
        return HookDecision(
            False,
            "Hard boundary: implementer/feature subagents must be spawned with native "
            'isolation="worktree". Re-run this Agent call with isolation="worktree" '
            "explicitly set. Merger subagents may operate in the integration worktree "
            "without isolation; read-only Explore/plan/review subagents are exempt.",
        )


class WritePathPolicy:
    TMP_NAMES = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp")
    VAR_PATTERN = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

    def __init__(self, cwd: str, environ: Mapping[str, str]) -> None:
        self.cwd = os.path.realpath(cwd)
        self.environ = environ
        self.roots = self.collect_roots()

    def real(self, path: str) -> str:
        return os.path.normpath(os.path.realpath(path))

    def is_under_roots(self, real_path: str, roots: list[str]) -> bool:
        candidate = os.path.normpath(real_path)
        for root in roots:
            base = os.path.normpath(root)
            if base == os.sep and candidate.startswith(os.sep):
                return True
            if candidate == base or candidate.startswith(base + os.sep):
                return True
        return False

    def allowed_roots(self) -> list[str]:
        return list(self.roots)

    def is_allowed(self, real_path: str) -> bool:
        if real_path == "/dev/null":
            return True
        return self.is_under_roots(real_path, self.roots)

    def git_output(self, args: list[str]) -> str:
        work_dir = self.cwd if os.path.isdir(self.cwd) else os.getcwd()
        try:
            result = subprocess.run(
                ["git", "-C", work_dir, *args],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout if result.returncode == 0 else ""

    def git_path(self, raw: str) -> str:
        text = raw.strip()
        if text.startswith('"') and text.endswith('"') and len(text) >= 2:
            text = text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if not os.path.isabs(text):
            text = os.path.join(self.cwd, text)
        return self.real(text)

    def collect_roots(self) -> list[str]:
        candidates: list[str] = []
        project_dir = self.environ.get("CLAUDE_PROJECT_DIR")
        if project_dir:
            candidates.append(project_dir)
        candidates.extend(self.TMP_NAMES)
        for name in ("TMPDIR", "TMP", "TEMP"):
            value = self.environ.get(name)
            if value:
                candidates.append(value)
        candidates.append(tempfile.gettempdir())

        git_common_out = self.git_output(["rev-parse", "--show-toplevel", "--git-common-dir"])
        for line in git_common_out.splitlines():
            if line.strip():
                candidates.append(self.git_path(line))
        for line in self.git_output(["worktree", "list", "--porcelain"]).splitlines():
            if line.startswith("worktree "):
                candidates.append(self.git_path(line.removeprefix("worktree ")))

        roots: list[str] = []
        for candidate in candidates:
            resolved = self.real(candidate)
            if resolved not in roots:
                roots.append(resolved)
        return roots

    def expand_target(self, raw_path: str) -> tuple[str, str | None]:
        text = raw_path.strip()
        if not text:
            return "", "empty write target"
        if text == "~" or text.startswith("~/"):
            home = self.environ.get("HOME") or str(Path.home())
            text = home + text[1:]
        elif text.startswith("~"):
            text = os.path.expanduser(text)
        if "$(" in text or "`" in text:
            return "", f"command substitution in write target is not allowed: {raw_path}"

        missing: list[str] = []

        def replace_var(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(2)
            if name in self.environ:
                return self.environ[name]
            missing.append(name)
            return ""

        expanded = self.VAR_PATTERN.sub(replace_var, text)
        if missing:
            return "", f"unresolved environment variable ${missing[0]} in write target"
        return expanded, None

    def non_glob_parent(self, path: str) -> str:
        current = path
        while glob.has_magic(current) and os.path.dirname(current) != current:
            current = os.path.dirname(current)
        if glob.has_magic(current):
            return self.real(os.path.dirname(current) or os.sep)
        return self.real(current)

    def check_target(self, raw_path: str, base_dir: str) -> str | None:
        expanded, error = self.expand_target(raw_path)
        if error is not None:
            return error
        joined = expanded if os.path.isabs(expanded) else os.path.join(base_dir, expanded)
        normalized = os.path.normpath(joined)
        if normalized == "/dev/null":
            return None
        if glob.has_magic(normalized):
            for match in glob.glob(normalized):
                if not self.is_allowed(self.real(match)):
                    return f"glob write target matches path outside allowed roots: {match}"
            parent = self.non_glob_parent(normalized)
            if not self.is_allowed(parent):
                return f"glob write target parent is outside allowed roots: {parent}"
            return None
        real_path = self.real(normalized)
        if self.is_allowed(real_path):
            return None
        return (
            "write target resolves outside allowed roots "
            f"(current git repo, linked worktrees, project dir, system tmp): "
            f"{raw_path} -> {real_path}"
        )


class BashWriteInspector:
    WRITE_REDIRECTS = frozenset({">", ">>", ">|", "<>", "&>", "&>>"})
    SEPARATORS = frozenset({";", "&&", "||", "|", "|&", "&", "\n", "(", ")"})
    ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
    HEREDOC_RE = re.compile(r"<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
    SIMPLE_WRAPPERS = frozenset({"command", "builtin", "nohup", "exec"})

    def __init__(self, paths: WritePathPolicy) -> None:
        self.paths = paths

    def strip_heredocs(self, command: str) -> str:
        kept: list[str] = []
        pending: list[tuple[str, bool]] = []
        for line in command.splitlines():
            if pending:
                delimiter, strip_tabs = pending[0]
                candidate = line.lstrip("\t") if strip_tabs else line
                if candidate == delimiter:
                    pending.pop(0)
                continue
            for match in self.HEREDOC_RE.finditer(line):
                pending.append((match.group(3), match.group(1) == "-"))
            kept.append(line)
        return "\n".join(kept)

    def normalize_separators(self, command: str) -> str:
        out: list[str] = []
        quote: str | None = None
        in_backtick = False
        index = 0
        while index < len(command):
            char = command[index]
            if quote != "'" and char == "\\" and index + 1 < len(command):
                out.append(command[index : index + 2])
                index += 2
                continue
            if quote is None and char == "`":
                out.append(" ) " if in_backtick else " ( ")
                in_backtick = not in_backtick
                index += 1
                continue
            if char in ("'", '"') and (quote is None or quote == char):
                quote = None if quote == char else char
            if char == "\n" and quote is None:
                out.append(" ; ")
            else:
                out.append(char)
            index += 1
        return "".join(out)

    def tokenize(self, command: str) -> list[str]:
        cleaned = self.normalize_separators(self.strip_heredocs(command))
        lexer = shlex.shlex(cleaned, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)

    def split_segments(self, tokens: list[str]) -> list[list[str]]:
        segments: list[list[str]] = []
        current: list[str] = []
        for token in tokens:
            if token in self.SEPARATORS:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append(token)
        if current:
            segments.append(current)
        return segments

    def positionals(self, args: list[str], value_flags: tuple[str, ...] = ()) -> list[str]:
        result: list[str] = []
        index = 0
        end_of_flags = False
        while index < len(args):
            arg = args[index]
            if not end_of_flags and arg == "--":
                end_of_flags = True
                index += 1
                continue
            if not end_of_flags and arg in value_flags:
                index += 2
                continue
            if not end_of_flags and arg.startswith("-") and arg != "-":
                index += 1
                continue
            if arg:
                result.append(arg)
            index += 1
        return result

    def strip_wrappers(self, tokens: list[str]) -> list[str]:
        argv = list(tokens)
        for _ in range(12):
            while argv and self.ASSIGNMENT_RE.match(argv[0]):
                argv = argv[1:]
            if not argv:
                break
            head = os.path.basename(argv[0])
            if head in self.SIMPLE_WRAPPERS:
                argv = argv[1:]
                continue
            if head == "env":
                rest = argv[1:]
                while rest and (
                    rest[0].startswith("-") or self.ASSIGNMENT_RE.match(rest[0])
                ):
                    rest = rest[1:]
                argv = rest
                continue
            if head == "sudo":
                rest = argv[1:]
                while rest and rest[0].startswith("-"):
                    flag = rest[0]
                    rest = rest[1:]
                    value_flags = (
                        "-u", "--user", "-g", "--group", "-p", "--prompt", "-h", "--host"
                    )
                    if flag in value_flags and rest:
                        rest = rest[1:]
                argv = rest
                continue
            break
        return argv

    def redirect_split(
        self, tokens: list[str]
    ) -> tuple[list[str], list[str], str | None]:
        targets: list[str] = []
        command_tokens: list[str] = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if (
                token.isdigit()
                and index + 1 < len(tokens)
                and tokens[index + 1] in self.WRITE_REDIRECTS
            ):
                index += 1
                continue
            if token in self.WRITE_REDIRECTS:
                if index + 1 >= len(tokens):
                    return [], [], f"missing target for shell redirect {token}"
                targets.append(tokens[index + 1])
                index += 2
                continue
            if token == ">&":
                if index + 1 >= len(tokens):
                    return [], [], "missing target for shell redirect >&"
                target = tokens[index + 1]
                if not target.isdigit() and target != "-":
                    targets.append(target)
                index += 2
                continue
            if token in ("<<", "<<<"):
                index += 2
                continue
            if token == "<":
                index += 2
                continue
            command_tokens.append(token)
            index += 1
        return command_tokens, targets, None

    def sed_targets(self, args: list[str]) -> list[str]:
        in_place = False
        expression_given = False
        index = 0
        end_of_flags = False
        positionals: list[str] = []
        while index < len(args):
            arg = args[index]
            if not end_of_flags and arg == "--":
                end_of_flags = True
                index += 1
                continue
            if not end_of_flags and arg in ("-e", "--expression", "-f", "--file"):
                expression_given = True
                index += 2
                continue
            if not end_of_flags and arg.startswith("--in-place"):
                in_place = True
                index += 1
                continue
            if not end_of_flags and arg.startswith("-") and arg != "-":
                if "i" in arg[1:]:
                    in_place = True
                index += 1
                continue
            if arg:
                positionals.append(arg)
            index += 1
        if not in_place:
            return []
        if not expression_given and positionals:
            return positionals[1:]
        return positionals

    def perl_targets(self, args: list[str]) -> list[str]:
        in_place = False
        script_given = False
        positionals: list[str] = []
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in ("-e", "-E"):
                script_given = True
                index += 2
                continue
            if arg.startswith("-") and arg != "-" and "i" in arg[1:]:
                in_place = True
            if arg.startswith("-") and arg != "-":
                index += 1
                continue
            if arg:
                positionals.append(arg)
            index += 1
        if not in_place:
            return []
        if not script_given and positionals:
            return positionals[1:]
        return positionals

    def flag_values(self, args: list[str], flags: tuple[str, ...]) -> list[str]:
        values: list[str] = []
        for index, arg in enumerate(args):
            if arg in flags and index + 1 < len(args):
                values.append(args[index + 1])
            for flag in flags:
                is_short_flag = len(flag) == 2 and flag.startswith("-")
                if (
                    is_short_flag
                    and arg.startswith(flag)
                    and len(arg) > 2
                    and not arg.startswith("--")
                ):
                    values.append(arg[2:])
        return values

    def cd_base_dir(self, argv: list[str], base_dir: str) -> str:
        args = [arg for arg in argv[1:] if not arg.startswith("-") and arg]
        if not args:
            target = self.paths.environ.get("HOME") or str(Path.home())
        elif args[0] == "-":
            return base_dir
        else:
            target, _ = self.paths.expand_target(args[0])
            target = target or args[0]
        if not os.path.isabs(target):
            target = os.path.join(base_dir, target)
        return os.path.normpath(target)

    def git_targets(self, argv: list[str], base_dir: str) -> list[tuple[str, str]]:
        rest = argv[1:]
        git_dir = base_dir
        while rest and rest[0].startswith("-"):
            flag = rest[0]
            rest = rest[1:]
            if flag in ("-C", "-c", "--git-dir", "--work-tree") and rest:
                if flag == "-C":
                    candidate, _ = self.paths.expand_target(rest[0])
                    candidate = candidate or rest[0]
                    joined = (
                        candidate if os.path.isabs(candidate) else os.path.join(git_dir, candidate)
                    )
                    git_dir = os.path.normpath(joined)
                rest = rest[1:]
        if not rest:
            return []
        subcommand = rest[0]
        sub_args = rest[1:]
        if subcommand == "worktree" and sub_args:
            action = sub_args[0]
            body = sub_args[1:]
            if action == "add":
                args = self.positionals(body, ("-b", "--branch", "--orphan", "--reason"))
                return [(args[0], git_dir)] if args else []
            if action in ("remove", "move"):
                return [(arg, git_dir) for arg in self.positionals(body)]
        if subcommand == "clone":
            args = self.positionals(
                sub_args,
                ("-b", "--branch", "--depth", "-o", "--origin", "-c", "--config", "-j", "--jobs"),
            )
            if len(args) >= 2:
                return [(args[-1], git_dir)]
        return []

    def command_targets(
        self, argv: list[str], base_dir: str, depth: int
    ) -> tuple[list[tuple[str, str]], str, str | None]:
        targets: list[tuple[str, str]] = []
        clean = self.strip_wrappers(argv)
        if not clean:
            return targets, base_dir, None
        name = os.path.basename(clean[0])
        args = clean[1:]

        if name in ("cd", "pushd"):
            return targets, self.cd_base_dir(clean, base_dir), None
        if name == "tee":
            targets.extend((arg, base_dir) for arg in self.positionals(args))
        elif name in ("touch", "mkdir", "rmdir", "rm", "unlink"):
            targets.extend(
                (arg, base_dir) for arg in self.positionals(args, ("-r", "--reference"))
            )
        elif name == "cp":
            for arg in self.flag_values(args, ("-t", "--target-directory")):
                targets.append((arg, base_dir))
            positionals = self.positionals(args, ("-t", "--target-directory"))
            if positionals:
                targets.append((positionals[-1], base_dir))
        elif name == "mv":
            targets.extend(
                (arg, base_dir)
                for arg in self.positionals(args, ("-t", "--target-directory"))
            )
            for arg in self.flag_values(args, ("-t", "--target-directory")):
                targets.append((arg, base_dir))
        elif name == "ln":
            for arg in self.flag_values(args, ("-t", "--target-directory")):
                targets.append((arg, base_dir))
            positionals = self.positionals(args, ("-t", "--target-directory"))
            if len(positionals) >= 2:
                targets.append((positionals[-1], base_dir))
        elif name == "install":
            install_flags = ("-m", "-o", "-g", "-t", "--mode", "--owner", "--group")
            positionals = self.positionals(args, install_flags)
            for arg in self.flag_values(args, ("-t", "--target-directory")):
                targets.append((arg, base_dir))
            if "-d" in args or "--directory" in args:
                targets.extend((arg, base_dir) for arg in positionals)
            elif positionals:
                targets.append((positionals[-1], base_dir))
        elif name == "sed":
            targets.extend((arg, base_dir) for arg in self.sed_targets(args))
        elif name == "perl":
            targets.extend((arg, base_dir) for arg in self.perl_targets(args))
        elif name == "dd":
            for arg in args:
                if arg.startswith("of=") and arg[3:]:
                    targets.append((arg[3:], base_dir))
        elif name in ("chmod", "chown", "chgrp"):
            targets.extend((arg, base_dir) for arg in self.positionals(args))
        elif name == "truncate":
            targets.extend((arg, base_dir) for arg in self.positionals(args, ("-s", "--size")))
        elif name == "git":
            targets.extend(self.git_targets(clean, base_dir))
        elif name == "curl":
            for arg in self.flag_values(args, ("-o", "--output")):
                if arg != "-":
                    targets.append((arg, base_dir))
        elif name == "wget":
            for arg in self.flag_values(args, ("-O", "--output-document")):
                if arg != "-":
                    targets.append((arg, base_dir))
        elif name in ("sh", "bash", "zsh"):
            for index, arg in enumerate(args):
                if arg.startswith("-") and "c" in arg[1:] and index + 1 < len(args):
                    if depth >= 4:
                        return [], base_dir, "shell -c nesting too deep to verify write targets"
                    return [], base_dir, self.find_violation(args[index + 1], base_dir, depth + 1)
        return targets, base_dir, None

    def segment_violation(
        self, tokens: list[str], base_dir: str, depth: int
    ) -> tuple[str | None, str]:
        command_tokens, redirect_targets, error = self.redirect_split(tokens)
        if error is not None:
            return error, base_dir
        for target in redirect_targets:
            violation = self.paths.check_target(target, base_dir)
            if violation is not None:
                return violation, base_dir

        targets, next_base, nested_error = self.command_targets(command_tokens, base_dir, depth)
        if nested_error is not None:
            return nested_error, base_dir
        for raw_target, target_base in targets:
            violation = self.paths.check_target(raw_target, target_base)
            if violation is not None:
                return violation, base_dir
        return None, next_base

    def find_violation(self, command: str, base_dir: str, depth: int = 0) -> str | None:
        if depth > 4:
            return "shell command nesting too deep to verify write targets"
        try:
            tokens = self.tokenize(command)
        except ValueError as exc:
            return f"could not parse shell command safely ({exc}); refusing write boundary bypass"
        current_base = base_dir
        for segment in self.split_segments(tokens):
            violation, current_base = self.segment_violation(segment, current_base, depth)
            if violation is not None:
                return violation
        return None


class HardBoundaryPolicy:
    FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

    def evaluate(
        self, payload: Mapping[str, Any], environ: Mapping[str, str] | None = None
    ) -> HookDecision:
        env = os.environ if environ is None else environ
        tool_name = payload.get("tool_name")
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return HookDecision(True)
        if tool_name in ("Agent", "Task"):
            return AgentIsolationPolicy().evaluate(tool_input)

        cwd_raw = payload.get("cwd")
        cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw else os.getcwd()
        if tool_name in self.FILE_TOOLS:
            raw_path = tool_input.get("file_path") or tool_input.get("notebook_path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return HookDecision(False, "File write tool call is missing a file path.")
            paths = WritePathPolicy(cwd, env)
            violation = paths.check_target(raw_path, paths.cwd)
            return HookDecision(violation is None, violation or "")
        if tool_name in ("Bash", "Monitor"):
            command = tool_input.get("command")
            if not isinstance(command, str):
                return HookDecision(True)
            inspector = BashWriteInspector(WritePathPolicy(cwd, env))
            violation = inspector.find_violation(command, os.path.realpath(cwd))
            return HookDecision(violation is None, violation or "")
        return HookDecision(True)


class HardBoundaryCli:
    def __init__(self, policy: HardBoundaryPolicy | None = None) -> None:
        self.policy = policy or HardBoundaryPolicy()

    def format_output(self, decision: HookDecision) -> str:
        if decision.allowed:
            return ""
        return json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": decision.reason,
                }
            }
        )

    def run(self) -> int:
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                decision = HookDecision(False, "Hard boundary hook input must be a JSON object.")
            else:
                decision = self.policy.evaluate(payload)
        except (json.JSONDecodeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            decision = HookDecision(False, f"Hard boundary hook could not evaluate input: {exc}")
        output = self.format_output(decision)
        if output:
            print(output)
        return 0


def main() -> int:
    return HardBoundaryCli().run()


if __name__ == "__main__":
    sys.exit(main())

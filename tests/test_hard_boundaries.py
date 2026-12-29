"""Tests for the PreToolUse hard-boundary hook and its Makefile/CLI wiring."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import run
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
HOOK_MODULE_PATH = ROOT / ".github" / "hard_boundaries.py"
HOOK_SCRIPT_PATH = ROOT / ".claude" / "hooks" / "hard-boundaries.sh"
PROJECT_SETTINGS_PATH = ROOT / ".claude" / "settings.json"


class HookModuleLoader:
    def load(self) -> Any:
        spec = importlib.util.spec_from_file_location("hard_boundaries", HOOK_MODULE_PATH)
        if spec is None or spec.loader is None:
            raise AssertionError(f"cannot load hook module at {HOOK_MODULE_PATH}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["hard_boundaries"] = module
        spec.loader.exec_module(module)
        return module


class GitFixture:
    """Real throwaway git repository with linked worktrees, cleaned up on exit."""

    def __init__(self) -> None:
        self.tmp: tempfile.TemporaryDirectory[str] | None = None
        self.base = Path()
        self.repo = Path()
        self.project_dir = Path()
        self.worktree_a = Path()
        self.worktree_b = Path()
        self.custom_tmp = Path()

    def __enter__(self) -> GitFixture:
        self.tmp = tempfile.TemporaryDirectory(prefix="hb-git-")
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.project_dir = self.base / "project-dir"
        self.worktree_a = self.base / "worktree-a"
        self.worktree_b = self.base / "external-worktrees" / "worktree-b"
        self.custom_tmp = self.base / "custom-tmp"
        for directory in (self.project_dir, self.custom_tmp):
            directory.mkdir(parents=True)
        self.repo.mkdir()
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.email", "test@example.com")
        self.git(self.repo, "config", "user.name", "Test User")
        (self.repo / "tracked.txt").write_text("hello\n", encoding="utf-8")
        (self.repo / "src").mkdir()
        self.git(self.repo, "add", "tracked.txt")
        self.git(self.repo, "commit", "-q", "-m", "init")
        self.git(self.repo, "worktree", "add", "-q", "-b", "wt-a", str(self.worktree_a))
        self.git(self.repo, "worktree", "add", "-q", "-b", "wt-b", str(self.worktree_b))
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self.tmp is not None:
            self.tmp.cleanup()

    def git(self, cwd: Path, *args: str) -> None:
        run(["git", *args], cwd=cwd, check=True, capture_output=True)

    def environ(self, **overrides: str) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("TMPDIR", None)
        env["CLAUDE_PROJECT_DIR"] = str(self.project_dir)
        env["TMPDIR"] = str(self.custom_tmp)
        env.update(overrides)
        return env

    def payload(
        self, tool_name: str, tool_input: dict[str, Any], cwd: Path | None = None
    ) -> dict[str, Any]:
        return {
            "hook_event_name": "PreToolUse",
            "cwd": str(cwd or self.worktree_a),
            "tool_name": tool_name,
            "tool_input": tool_input,
        }


class ContainmentUnitTest(unittest.TestCase):
    def test_containment_handles_roots_boundaries_and_tmp(self) -> None:
        hook = HookModuleLoader().load()
        policy = hook.WritePathPolicy("/tmp", {})
        roots = ["/private/tmp", "/opt/project", "/opt/worktrees/w1"]
        self.assertTrue(policy.is_under_roots("/opt/project/src/a.py", roots))
        self.assertTrue(policy.is_under_roots("/opt/worktrees/w1/a.py", roots))
        self.assertTrue(policy.is_under_roots("/private/tmp/a.txt", roots))
        self.assertFalse(policy.is_under_roots("/opt/project_evil/a.py", roots))
        self.assertFalse(policy.is_under_roots("/opt/worktrees/w1/../w2/a.py", roots))
        self.assertFalse(policy.is_under_roots("/Users/someone/a.py", roots))
        self.assertFalse(policy.is_under_roots("/etc/hosts", roots))


class WriteBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = GitFixture()
        self.sandbox.__enter__()
        self.hook = HookModuleLoader().load()
        self.policy = self.hook.HardBoundaryPolicy()

    def tearDown(self) -> None:
        self.sandbox.__exit__(None, None, None)

    def decision(self, tool_name: str, tool_input: dict[str, Any], cwd: Path | None = None):
        payload = self.sandbox.payload(tool_name, tool_input, cwd)
        return self.policy.evaluate(payload, self.sandbox.environ())

    def test_file_tools_allow_worktrees_git_metadata_project_and_tmp(self) -> None:
        targets = [
            (self.sandbox.worktree_a / "src" / "new.py").as_posix(),
            (self.sandbox.worktree_b / "deep" / "new.py").as_posix(),
            (self.sandbox.repo / "main.txt").as_posix(),
            (self.sandbox.repo / ".git" / "COMMIT_EDITMSG").as_posix(),
            (self.sandbox.project_dir / "notes.md").as_posix(),
            "/tmp/hb-allowed-test.txt",
            "/private/tmp/hb-allowed-test.txt",
            str(self.sandbox.custom_tmp / "scratch.txt"),
            str(self.sandbox.custom_tmp / "sub" / "scratch.txt"),
            "/dev/null",
        ]
        for tool_name in ("Write", "Edit", "MultiEdit"):
            for target in targets:
                with self.subTest(tool=tool_name, target=target):
                    decision = self.decision(tool_name, {"file_path": target})
                    self.assertTrue(decision.allowed, decision.reason)
        notebook_ok = self.decision(
            "NotebookEdit", {"notebook_path": str(self.sandbox.worktree_a / "nb.ipynb")}
        )
        self.assertTrue(notebook_ok.allowed, notebook_ok.reason)

    def test_file_tools_deny_outside_repo_worktree_project_and_tmp(self) -> None:
        roots = HookModuleLoader().load().WritePathPolicy(
            str(self.sandbox.worktree_a), self.sandbox.environ()
        ).allowed_roots()
        self.assertIn(os.path.realpath(self.sandbox.worktree_b), roots)
        outside = [
            "/etc/hb-should-not-exist.conf",
            "/usr/local/bin/hb-bad",
            "/Users/junran/Documents/hb-should-not-exist.txt",
            "/opt/hb-not-a-worktree/file.txt",
            str(Path.home() / ".claude" / "settings.json"),
        ]
        for target in outside:
            with self.subTest(target=target):
                decision = self.decision("Write", {"file_path": target})
                self.assertFalse(decision.allowed)
                self.assertTrue(decision.reason)

    def test_relative_file_path_resolves_against_hook_cwd(self) -> None:
        ok = self.decision("Write", {"file_path": "src/relative.py"})
        self.assertTrue(ok.allowed, ok.reason)
        escape = self.decision("Edit", {"file_path": "hb-rel-outside.conf"}, cwd=Path("/etc"))
        self.assertFalse(escape.allowed)
        outside_target = self.decision("Write", {"file_path": "/etc/hb-abs-outside.conf"})
        self.assertFalse(outside_target.allowed)

    def test_symlink_escape_and_dangling_denied_but_inside_allowed(self) -> None:
        escape_link = self.sandbox.worktree_a / "escape-link"
        escape_link.symlink_to(Path("/etc"))
        dangling_link = self.sandbox.worktree_a / "dangling-link"
        dangling_link.symlink_to("/etc/hb-nonexistent-dir-for-test")
        inside_target = self.sandbox.worktree_a / "real-dir"
        inside_target.mkdir()
        inside_link = self.sandbox.worktree_a / "inside-link"
        inside_link.symlink_to(inside_target, target_is_directory=True)

        via_symlink = self.decision(
            "Write", {"file_path": str(escape_link / "hb-denied.conf")}
        )
        self.assertFalse(via_symlink.allowed, "symlink into /etc must be denied")

        via_dangling = self.decision(
            "Write", {"file_path": str(dangling_link / "child.txt")}
        )
        self.assertFalse(via_dangling.allowed, "dangling symlink outside must be denied")

        via_inside = self.decision(
            "Write", {"file_path": str(inside_link / "child.txt")}
        )
        self.assertTrue(via_inside.allowed, via_inside.reason)

        bash_escape = self.decision(
            "Bash", {"command": f"echo x > {escape_link}/hb-bash-escape.conf"}
        )
        self.assertFalse(bash_escape.allowed, "Bash write through escaping symlink must be denied")

    def test_system_var_tmp_realpath_allowed_but_similar_prefix_denied(self) -> None:
        real_var_tmp = os.path.realpath("/var/tmp")
        if os.path.isdir(real_var_tmp):
            ok = self.decision("Write", {"file_path": str(Path(real_var_tmp) / "hb-test.tmp")})
            self.assertTrue(ok.allowed, ok.reason)
        bad_prefix = self.decision("Write", {"file_path": "/var/tmp-sibling-fake/hb-test.tmp"})
        self.assertFalse(bad_prefix.allowed)

    def test_custom_tmpdir_is_allowed_without_widening_to_parent(self) -> None:
        env = self.sandbox.environ()
        env["TMPDIR"] = "/nonexistent-custom-tmp-hb"
        payload = self.sandbox.payload(
            "Write", {"file_path": "/nonexistent-custom-tmp-hb/a/b.txt"}
        )
        self.assertTrue(self.policy.evaluate(payload, env).allowed)
        parent = self.sandbox.payload(
            "Write", {"file_path": "/nonexistent-custom-tmp-hb-sibling/a.txt"}
        )
        self.assertFalse(self.policy.evaluate(parent, env).allowed)


class BashWriteBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = GitFixture()
        self.sandbox.__enter__()
        self.hook = HookModuleLoader().load()
        self.policy = self.hook.HardBoundaryPolicy()

    def tearDown(self) -> None:
        self.sandbox.__exit__(None, None, None)

    def bash(self, command: str) -> Any:
        payload = self.sandbox.payload("Bash", {"command": command})
        return self.policy.evaluate(payload, self.sandbox.environ())

    def assert_denied(self, command: str) -> None:
        decision = self.bash(command)
        self.assertFalse(decision.allowed, f"expected Bash to be denied: {command}")
        self.assertTrue(decision.reason)

    def assert_allowed(self, command: str) -> None:
        decision = self.bash(command)
        self.assertTrue(
            decision.allowed,
            f"expected Bash to be allowed: {command}: {decision.reason}",
        )

    def test_read_only_and_in_bounds_commands_are_allowed(self) -> None:
        wt = str(self.sandbox.worktree_a)
        for command in (
            "ls -la && git status --short",
            "git log -5 --oneline",
            "make test-agent",
            "uv run pytest -q",
            "python3 -c \"print('a > b')\"",
            "grep foo src/a.py | head -n 5",
            f"echo hello > {wt}/out.txt",
            f"echo hello >> {wt}/out.txt",
            f"make test 2> {self.sandbox.custom_tmp}/err.log",
            "echo hi > /tmp/hb-out.txt && echo there >> /private/tmp/hb-out.txt",
            "cmd > /dev/null 2>&1",
            "echo hi 2>&1",
            f"cat <<EOF > {wt}/heredoc.txt\nhello > world\nEOF",
            f"cd {wt}/src && echo ok > local.txt",
            f"cd /etc; cd {wt}; touch ok.txt",
            f"make check | tee {wt}/build.log",
            f"cp /etc/hosts {wt}/hosts-copy",
            f"rm -f {wt}/*.log",
            "sed 's/a/b/' /etc/hosts",
            f"sed -i 's/a/b/' {wt}/tracked.txt",
        ):
            with self.subTest(command=command):
                self.assert_allowed(command)

    def test_redirections_outside_are_denied(self) -> None:
        for command in (
            "echo bad > /etc/hb-redir-test",
            "echo bad >> /usr/local/hb-redir-test",
            "echo bad > \"$HOME/hb-redir-test\"",
            "echo bad > ~/hb-redir-test",
            "echo bad &> /etc/hb-redirect-both",
            "echo bad > \"$UNKNOWN_HB_VAR/out.txt\"",
            "echo bad > /tmp/../etc/hb-traversal",
            "echo 'unterminated > /etc/x",
        ):
            with self.subTest(command=command):
                self.assert_denied(command)

    def test_cd_and_subshell_and_nesting_track_working_directory(self) -> None:
        wt = str(self.sandbox.worktree_a)
        for command in (
            "cd /etc && echo bad > hb-cd-test",
            "cd /etc\ntouch hb-newline-test",
            "(cd /etc && touch hb-subshell-test)",
            "bash -c 'echo bad > /etc/hb-bash-c-test'",
            "sh -c 'cd /etc && touch hb-sh-c-test'",
            "echo $(echo bad > /etc/hb-subst-test)",
        ):
            with self.subTest(command=command):
                self.assert_denied(command)
        self.assert_allowed(f"cd /tmp && echo ok > hb-tmp-cd.txt && cd {wt}")

    def test_mutating_commands_outside_are_denied_and_inside_allowed(self) -> None:
        wt = str(self.sandbox.worktree_a)
        denied = [
            "echo x | tee /etc/hb-tee",
            f"echo x | tee -a {wt}/ok.log && echo y | tee /usr/hb-tee",
            f"cp {wt}/tracked.txt /etc/hb-cp-dest",
            f"mv {wt}/tracked.txt /etc/hb-mv-dest",
            "mv /etc/hosts " + wt + "/moved-hosts",
            "rm -rf /etc/hb-rm-target",
            "rm -rf ~",
            "mkdir -p /usr/local/hb-dir",
            "touch /etc/hb-touch",
            "unlink /etc/hb-unlink",
            "rmdir /etc/hb-rmdir",
            "sed -i '' -e 's/a/b/' /etc/hb-sed-inplace",
            "sed --in-place 's/a/b/' /etc/hb-sed-long",
            "perl -pi -e 's/a/b/' /etc/hb-perl",
            "dd if=/dev/zero of=/etc/hb-dd bs=1 count=1",
            "ln -s /etc/hosts /etc/hb-link",
            "install -m 755 /bin/echo /usr/local/bin/hb-install",
            "chmod 777 /etc/hosts",
            "chown root /etc/hosts",
            "truncate -s 0 /etc/hb-truncate",
            "git worktree add /etc/hb-wt-test -b hb-test",
            "git clone https://example.com/repo.git /etc/hb-clone",
            "curl -sL https://example.com -o /etc/hb-curl",
            "wget -O /etc/hb-wget https://example.com",
            "rm -f /etc/hb-glob-*",
        ]
        for command in denied:
            with self.subTest(command=command):
                self.assert_denied(command)
        allowed = [
            f"cp /etc/hosts {wt}/hosts",
            f"mv {wt}/tracked.txt {wt}/renamed.txt",
            f"mkdir -p {wt}/new-dir",
            f"touch {wt}/touched.txt",
            f"install -d {wt}/install-dir",
            f"dd if=/dev/zero of={self.sandbox.custom_tmp}/out.img bs=1 count=1",
        ]
        for command in allowed:
            with self.subTest(command=command):
                self.assert_allowed(command)


class AgentIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.hook = HookModuleLoader().load()
        self.policy = self.hook.HardBoundaryPolicy()

    def agent(self, tool_input: dict[str, Any]) -> Any:
        payload = {
            "hook_event_name": "PreToolUse",
            "cwd": str(ROOT),
            "tool_name": "Agent",
            "tool_input": tool_input,
        }
        return self.policy.evaluate(payload, dict(os.environ))

    def test_implementer_roles_require_native_worktree_isolation(self) -> None:
        for subagent_type in (
            "feature",
            "refactoring",
            "bug-fix",
            "perf-issue",
            "implementer",
        ):
            for isolation in (None, "remote", "wrong"):
                tool_input: dict[str, Any] = {
                    "subagent_type": subagent_type,
                    "description": "Do task",
                    "prompt": "Implement the thing",
                }
                if isolation is not None:
                    tool_input["isolation"] = isolation
                with self.subTest(subagent_type=subagent_type, isolation=isolation):
                    self.assertFalse(self.agent(tool_input).allowed)
            self.assertTrue(
                self.agent({**tool_input, "isolation": "worktree"}).allowed
            )

    def test_recognizable_implementer_names_and_descriptions_are_enforced(self) -> None:
        cases = [
            {
                "subagent_type": "general-purpose",
                "name": "ticket193-implementer",
                "description": "Implement #193",
                "prompt": "Write code",
            },
            {
                "subagent_type": "claude",
                "description": "feature 实现",
                "prompt": "实现这个功能",
            },
            {
                "subagent_type": "general-purpose",
                "description": "Implement the auth module",
                "prompt": "Write code",
            },
        ]
        for tool_input in cases:
            with self.subTest(tool_input=tool_input):
                self.assertFalse(self.agent(tool_input).allowed)
                self.assertTrue(
                    self.agent({**tool_input, "isolation": "worktree"}).allowed
                )

    def test_merger_can_run_in_integration_worktree_without_isolation(self) -> None:
        for tool_input in (
            {
                "subagent_type": "general-purpose",
                "name": "merger193",
                "description": "Merge branches",
                "prompt": "You are the merger. Merge feature branches into integration.",
            },
            {
                "subagent_type": "merger",
                "description": "Integrate branches",
                "prompt": "Merge into integration branch",
            },
            {
                "subagent_type": "general-purpose",
                "description": "merger",
                "prompt": "Integrate branches",
            },
        ):
            with self.subTest(tool_input=tool_input):
                self.assertTrue(self.agent(tool_input).allowed)
                self.assertTrue(
                    self.agent({**tool_input, "isolation": "worktree"}).allowed
                )

    def test_legacy_task_tool_name_is_checked_like_agent(self) -> None:
        payload = {
            "hook_event_name": "PreToolUse",
            "cwd": str(ROOT),
            "tool_name": "Task",
            "tool_input": {
                "subagent_type": "feature",
                "description": "Build",
                "prompt": "Build it",
            },
        }
        self.assertFalse(self.policy.evaluate(payload, dict(os.environ)).allowed)

    def test_readonly_explore_plan_and_review_agents_are_not_forced_into_worktrees(self) -> None:
        cases = [
            {
                "subagent_type": "Explore",
                "description": "Find feature code",
                "prompt": "Explore how feature X is implemented across modules",
            },
            {
                "subagent_type": "general-purpose",
                "name": "spec192-explorer",
                "description": "Explore spec",
                "prompt": "Read and summarize",
            },
            {
                "subagent_type": "claude-code-guide",
                "description": "Check docs",
                "prompt": "Look up hook docs",
            },
            {
                "subagent_type": "Plan",
                "description": "Plan feature",
                "prompt": "Plan the feature implementation",
            },
            {
                "subagent_type": "general-purpose",
                "name": "feature-reviewer",
                "description": "Review feature branch",
                "prompt": "Code review of implementation",
            },
            {
                "subagent_type": "general-purpose",
                "description": "Summarize git history",
                "prompt": "Summarize recent commits",
            },
        ]
        for tool_input in cases:
            with self.subTest(tool_input=tool_input):
                self.assertTrue(self.agent(tool_input).allowed)


class HookCliAndSettingsTest(unittest.TestCase):
    def run_command(self, cmd: list[str], payload_text: str, env: dict[str, str]) -> Any:
        return run(
            cmd,
            input=payload_text,
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )

    def test_make_target_and_shell_hook_emit_deny_json_and_never_allow(self) -> None:
        outside_payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "cwd": str(ROOT),
                "tool_name": "Write",
                "tool_input": {"file_path": "/etc/hb-cli-deny-test.conf"},
            }
        )
        inside_payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "cwd": str(ROOT),
                "tool_name": "Write",
                "tool_input": {"file_path": str(ROOT / "src" / "ok.py")},
            }
        )
        for cmd in (
            ["make", "-s", "--no-print-directory", "hard-boundaries"],
            ["bash", str(HOOK_SCRIPT_PATH)],
        ):
            with self.subTest(cmd=cmd):
                env = {**os.environ, "CLAUDE_PROJECT_DIR": str(ROOT)}
                denied = self.run_command(cmd, outside_payload, env)
                self.assertEqual(0, denied.returncode, denied.stderr)
                data = json.loads(denied.stdout)
                specific = data["hookSpecificOutput"]
                self.assertEqual("PreToolUse", specific["hookEventName"])
                self.assertEqual("deny", specific["permissionDecision"])
                self.assertTrue(specific["permissionDecisionReason"])

                allowed = self.run_command(cmd, inside_payload, env)
                self.assertEqual(0, allowed.returncode, allowed.stderr)
                self.assertEqual("", allowed.stdout.strip())

    def test_invalid_json_fails_closed_with_deny_json(self) -> None:
        result = self.run_command(
            ["make", "-s", "--no-print-directory", "hard-boundaries"],
            "{not json",
            {**os.environ, "CLAUDE_PROJECT_DIR": str(ROOT)},
        )
        self.assertEqual(0, result.returncode, result.stderr)
        decision = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual("deny", decision)

    def test_shell_hook_fails_closed_when_make_target_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_command(
                ["bash", str(HOOK_SCRIPT_PATH)],
                "{}",
                {**os.environ, "CLAUDE_PROJECT_DIR": tmp},
            )
            self.assertNotEqual(0, result.returncode)

    def test_project_settings_register_pretooluse_hook_fail_closed(self) -> None:
        settings = json.loads(PROJECT_SETTINGS_PATH.read_text(encoding="utf-8"))
        pre_tool_use = settings["hooks"]["PreToolUse"]
        matched: list[dict[str, Any]] = []
        for group in pre_tool_use:
            matcher = group.get("matcher", "")
            for name in ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "Agent"):
                if re.search(matcher, name):
                    matched.append(group)
        self.assertTrue(matched, "expected PreToolUse group matching target tools")
        commands = [
            hook
            for group in pre_tool_use
            for hook in group["hooks"]
            if "hard-boundaries.sh" in hook.get("command", "")
        ]
        self.assertEqual(1, len(commands))
        self.assertEqual("block", commands[0].get("onFailure"))
        self.assertEqual(
            'bash "$CLAUDE_PROJECT_DIR/.claude/hooks/hard-boundaries.sh"',
            commands[0]["command"],
        )


if __name__ == "__main__":
    unittest.main()

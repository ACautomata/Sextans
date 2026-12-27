"""Template-only files are removed in repositories created from this template."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from subprocess import run
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PATH = ROOT / ".github" / "bootstrap_repo.py"
MAKEFILE_PATH = ROOT / "Makefile"
TEMPLATE_ONLY = ("tests", ".env.example")
KEPT_FILES = ("README.md", "REVIEW.md")


class ModuleLoader:
    def load(self, name: str, path: Path) -> object:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module


bootstrap_repo = ModuleLoader().load("bootstrap_repo_template_cleanup", BOOTSTRAP_PATH)


class TemplateCleanupEnvironment:
    """Throwaway repository root containing template-only paths and unrelated files."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def populate(self) -> None:
        (self.root / "tests").mkdir(parents=True)
        (self.root / "tests" / "test_sample.py").write_text("", encoding="utf-8")
        (self.root / ".env.example").write_text("KEY=\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("__pycache__/\n*.py[codz]\n", encoding="utf-8")
        for name in KEPT_FILES:
            (self.root / name).write_text("# Project\n", encoding="utf-8")
        self.write_manifest()
        self.git("init", "--quiet")
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "initial template commit")

    def write_manifest(self) -> None:
        manifest: dict[str, str] = {}
        env_example = self.root / ".env.example"
        if env_example.is_file():
            manifest[".env.example"] = hashlib.sha256(env_example.read_bytes()).hexdigest()
        tests = self.root / "tests"
        if tests.is_dir():
            for child in sorted(tests.rglob("*")):
                if not child.is_file() or child.is_symlink():
                    continue
                relative = child.relative_to(self.root).as_posix()
                if "__pycache__" in child.parts or child.suffix in (".pyc", ".pyo"):
                    continue
                manifest[relative] = hashlib.sha256(child.read_bytes()).hexdigest()
        manifest_path = self.root / ".github" / "template_manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(dict(sorted(manifest.items())), indent=2) + "\n", encoding="utf-8"
        )

    def git_env(self) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        return env

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        completed = run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=self.root,
            text=True,
            capture_output=True,
            env=self.git_env(),
        )
        assert completed.returncode == 0, completed.stderr
        return completed

    def remaining(self) -> list[str]:
        return [relative for relative in TEMPLATE_ONLY if (self.root / relative).exists()]


class TemplateCleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.environment = TemplateCleanupEnvironment(root)
        self.environment.populate()
        self.enterContext(mock.patch.object(bootstrap_repo, "ROOT", root))
        self.enterContext(
            mock.patch.object(bootstrap_repo.Bootstrapper, "load_state", return_value={})
        )

    def run_cleanup(
        self,
        *,
        is_template: str = "false",
        dry_run: bool = False,
        state: dict | None = None,
    ) -> tuple[object, mock.MagicMock]:
        if is_template == "error":
            completed = subprocess.CompletedProcess(["gh"], 1, "", "gh: unavailable")
        else:
            completed = subprocess.CompletedProcess(["gh"], 0, f"{is_template}\n", "")
        with mock.patch.object(bootstrap_repo.Bootstrapper, "gh", return_value=completed) as gh:
            bootstrapper = bootstrap_repo.Bootstrapper(auto=True, dry_run=dry_run)
            if state is not None:
                bootstrapper.done.update(state)
            bootstrapper.step_template_cleanup()
        return bootstrapper, gh

    def assert_kept_files(self) -> None:
        for name in KEPT_FILES:
            self.assertTrue((self.environment.root / name).is_file(), name)

    def test_template_repository_keeps_template_only_files(self) -> None:
        bootstrapper, gh = self.run_cleanup(is_template="true")
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assert_kept_files()
        self.assertEqual([], bootstrapper.actions)
        self.assertEqual([], bootstrapper.warnings)
        self.assertTrue(bootstrapper.done.get("template"))
        self.assertEqual(1, gh.call_count)

    def test_template_repository_skips_gh_once_confirmed(self) -> None:
        bootstrapper, gh = self.run_cleanup(is_template="true")
        with mock.patch.object(bootstrap_repo.Bootstrapper, "gh") as next_gh:
            next_bootstrapper = bootstrap_repo.Bootstrapper(auto=True)
            next_bootstrapper.done.update(bootstrapper.done)
            next_bootstrapper.step_template_cleanup()
        self.assertEqual(0, next_gh.call_count)
        self.assertEqual([], next_bootstrapper.actions)
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertEqual(1, gh.call_count)

    def test_derived_repository_removes_template_only_files(self) -> None:
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual([], self.environment.remaining())
        self.assert_kept_files()
        self.assertEqual(
            ["removed template-only files: tests/, .env.example"],
            bootstrapper.actions,
        )
        self.assertEqual([], bootstrapper.warnings)
        self.assertTrue(bootstrapper.done.get("template_cleanup"))

    def test_derived_repository_second_run_is_idempotent(self) -> None:
        first, _ = self.run_cleanup(is_template="false")
        with mock.patch.object(bootstrap_repo.Bootstrapper, "gh") as persisted_gh:
            persisted = bootstrap_repo.Bootstrapper(auto=True)
            persisted.done.update(first.done)
            persisted.step_template_cleanup()
        self.assertEqual(0, persisted_gh.call_count)
        self.assertEqual([], persisted.actions)
        second, _ = self.run_cleanup(is_template="false")
        self.assertEqual([], second.actions)
        self.assertEqual([], second.warnings)
        self.assertTrue(second.done.get("template_cleanup"))

    def test_dry_run_reports_without_deleting(self) -> None:
        bootstrapper, _ = self.run_cleanup(is_template="false", dry_run=True)
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertEqual(
            ["would remove template-only files: tests/, .env.example"],
            bootstrapper.actions,
        )
        self.assertNotIn("template_cleanup", bootstrapper.done)

    def test_unknown_template_status_warns_and_keeps_files(self) -> None:
        bootstrapper, _ = self.run_cleanup(is_template="error")
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertEqual([], bootstrapper.actions)
        self.assertTrue(
            any(
                "could not determine whether this is a template repository" in w
                for w in bootstrapper.warnings
            )
        )
        self.assertNotIn("template_cleanup", bootstrapper.done)
        self.assertNotIn("template", bootstrapper.done)

    def test_garbage_template_status_warns_and_keeps_files(self) -> None:
        bootstrapper, _ = self.run_cleanup(is_template="maybe")
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertTrue(bootstrapper.warnings)

    def test_missing_template_only_paths_are_skipped(self) -> None:
        (self.environment.root / "tests" / "test_sample.py").unlink()
        (self.environment.root / "tests").rmdir()
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual([], self.environment.remaining())
        self.assertEqual(["removed template-only files: .env.example"], bootstrapper.actions)
        self.assertTrue(bootstrapper.done.get("template_cleanup"))

    def test_nothing_to_remove_finishes_without_action(self) -> None:
        (self.environment.root / "tests" / "test_sample.py").unlink()
        (self.environment.root / "tests").rmdir()
        (self.environment.root / ".env.example").unlink()
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual([], bootstrapper.actions)
        self.assertTrue(bootstrapper.done.get("template_cleanup"))

    def test_untracked_user_file_in_tests_keeps_tests_with_warning(self) -> None:
        (self.environment.root / "tests" / "test_user.py").write_text("", encoding="utf-8")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(["tests"], self.environment.remaining())
        self.assertTrue((self.environment.root / "tests" / "test_sample.py").is_file())
        self.assertTrue((self.environment.root / "tests" / "test_user.py").is_file())
        self.assertTrue(any("kept tests" in warning for warning in bootstrapper.warnings))
        self.assertEqual(["removed template-only files: .env.example"], bootstrapper.actions)
        self.assertTrue(bootstrapper.done.get("template_cleanup"))

    def test_tracked_user_file_in_tests_keeps_tests_with_warning(self) -> None:
        (self.environment.root / "tests" / "test_user.py").write_text("", encoding="utf-8")
        self.environment.git("add", "--all")
        self.environment.git("commit", "--quiet", "-m", "add user test")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(["tests"], self.environment.remaining())
        self.assertTrue((self.environment.root / "tests" / "test_user.py").is_file())
        self.assertTrue(any("kept tests" in warning for warning in bootstrapper.warnings))

    def test_ignored_user_file_in_tests_keeps_tests_with_warning(self) -> None:
        exclude = self.environment.root / ".git" / "info" / "exclude"
        exclude.write_text("*.local\n", encoding="utf-8")
        (self.environment.root / "tests" / "keep.local").write_text("data\n", encoding="utf-8")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(["tests"], self.environment.remaining())
        self.assertTrue((self.environment.root / "tests" / "keep.local").is_file())
        self.assertTrue(any("kept tests" in warning for warning in bootstrapper.warnings))
        self.assertEqual(["removed template-only files: .env.example"], bootstrapper.actions)

    def test_python_bytecode_cache_does_not_block_removal(self) -> None:
        cache = self.environment.root / "tests" / "__pycache__"
        cache.mkdir()
        (cache / "test_sample.cpython-312.pyc").write_bytes(b"")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual([], self.environment.remaining())
        self.assertEqual(
            ["removed template-only files: tests/, .env.example"], bootstrapper.actions
        )
        self.assertEqual([], bootstrapper.warnings)

    def test_modified_env_example_is_kept_with_warning(self) -> None:
        env_example = self.environment.root / ".env.example"
        env_example.write_text("CUSTOM=\n", encoding="utf-8")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual([".env.example"], self.environment.remaining())
        self.assertEqual("CUSTOM=\n", env_example.read_text(encoding="utf-8"))
        self.assertTrue(any("kept .env.example" in warning for warning in bootstrapper.warnings))
        self.assertEqual(["removed template-only files: tests/"], bootstrapper.actions)

    def test_committed_change_to_env_example_is_kept_with_warning(self) -> None:
        env_example = self.environment.root / ".env.example"
        env_example.write_text("CUSTOM=\n", encoding="utf-8")
        self.environment.git("add", "--all")
        self.environment.git("commit", "--quiet", "-m", "customize env example")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertEqual([], bootstrapper.actions)
        self.assertTrue(any("kept .env.example" in warning for warning in bootstrapper.warnings))
        self.assertTrue(
            any(
                "could not verify template-only files" in warning
                for warning in bootstrapper.warnings
            )
        )
        self.assertNotIn("template_cleanup", bootstrapper.done)

    def test_non_git_checkout_warns_and_keeps_files(self) -> None:
        shutil.rmtree(self.environment.root / ".git")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertTrue(
            any(
                "could not verify template-only files" in warning
                for warning in bootstrapper.warnings
            )
        )
        self.assertEqual([], bootstrapper.actions)
        self.assertNotIn("template_cleanup", bootstrapper.done)

    def test_multi_commit_template_change_after_root_still_removes(self) -> None:
        (self.environment.root / "tests" / "test_sample.py").write_text(
            "# template v2\n", encoding="utf-8"
        )
        (self.environment.root / ".env.example").write_text("KEY=v2\n", encoding="utf-8")
        self.environment.write_manifest()
        self.environment.git("add", "--all")
        self.environment.git("commit", "--quiet", "-m", "template files updated after root commit")
        commit_count = int(self.environment.git("rev-list", "--count", "HEAD").stdout.strip())
        self.assertGreaterEqual(commit_count, 2)
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual([], self.environment.remaining())
        self.assertEqual(
            ["removed template-only files: tests/, .env.example"], bootstrapper.actions
        )
        self.assertEqual([], bootstrapper.warnings)
        self.assertTrue(bootstrapper.done.get("template_cleanup"))

    def test_shallow_clone_keeps_paths_with_warning(self) -> None:
        (self.environment.root / "tests" / "test_sample.py").write_text(
            "user tests\n", encoding="utf-8"
        )
        (self.environment.root / "tests" / "test_user.py").write_text(
            "user added\n", encoding="utf-8"
        )
        self.environment.git("add", "--all")
        self.environment.git("commit", "--quiet", "-m", "user tests")
        clone_root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "clone"
        cloned = run(
            [
                "git",
                "clone",
                "--quiet",
                "--depth",
                "1",
                f"file://{self.environment.root}",
                str(clone_root),
            ],
            text=True,
            capture_output=True,
            env=self.environment.git_env(),
        )
        self.assertEqual(0, cloned.returncode, cloned.stderr)
        shallow = run(
            ["git", "rev-parse", "--is-shallow-repository"],
            cwd=clone_root,
            text=True,
            capture_output=True,
            env=self.environment.git_env(),
        )
        self.assertEqual("true", shallow.stdout.strip())
        with mock.patch.object(bootstrap_repo, "ROOT", clone_root):
            bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertTrue((clone_root / "tests" / "test_sample.py").is_file())
        self.assertTrue((clone_root / "tests" / "test_user.py").is_file())
        self.assertTrue((clone_root / ".env.example").is_file())
        self.assertEqual([], bootstrapper.actions)
        self.assertTrue(any("shallow" in warning for warning in bootstrapper.warnings))
        self.assertTrue(any("kept tests" in warning for warning in bootstrapper.warnings))
        self.assertNotIn("template_cleanup", bootstrapper.done)

    def test_developer_global_git_config_does_not_break_git_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config_root = base / "config"
            hooks = config_root / "hooks"
            hooks.mkdir(parents=True)
            hook = hooks / "pre-commit"
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
            global_config = config_root / "gitconfig"
            global_config.write_text(
                "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n"
                f"[core]\n\thooksPath = {hooks}\n",
                encoding="utf-8",
            )
            root = base / "repo"
            environment = TemplateCleanupEnvironment(root)
            with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
                environment.populate()
                cloned = run(
                    [
                        "git",
                        "clone",
                        "--quiet",
                        "--depth",
                        "1",
                        f"file://{root}",
                        str(base / "clone"),
                    ],
                    text=True,
                    capture_output=True,
                    env=environment.git_env(),
                )
                self.assertEqual(0, cloned.returncode, cloned.stderr)
                with mock.patch.object(bootstrap_repo, "ROOT", root):
                    bootstrapper, _ = self.run_cleanup(is_template="false")
            self.assertEqual([], environment.remaining())
            self.assertEqual([], bootstrapper.warnings)

    def test_squashed_root_with_user_tests_keeps_all_paths_with_warning(self) -> None:
        squashed_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (squashed_root / "tests").mkdir()
        (squashed_root / "tests" / "test_sample.py").write_text("user own test\n", encoding="utf-8")
        (squashed_root / ".env.example").write_text("KEY=\n", encoding="utf-8")
        manifest_path = squashed_root / ".github" / "template_manifest.json"
        manifest_path.parent.mkdir(parents=True)
        manifest_path.write_text(
            json.dumps(
                {
                    ".env.example": hashlib.sha256(b"KEY=\n").hexdigest(),
                    "tests/test_sample.py": hashlib.sha256(b"").hexdigest(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        environment = TemplateCleanupEnvironment(squashed_root)
        environment.git("init", "--quiet")
        environment.git("add", "--all")
        environment.git("commit", "--quiet", "-m", "squashed user history")
        with mock.patch.object(bootstrap_repo, "ROOT", squashed_root):
            bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertTrue((squashed_root / "tests" / "test_sample.py").is_file())
        self.assertTrue((squashed_root / ".env.example").is_file())
        self.assertEqual([], bootstrapper.actions)
        self.assertTrue(
            any(
                "could not verify template-only files" in warning
                for warning in bootstrapper.warnings
            )
        )
        self.assertTrue(any("kept tests" in warning for warning in bootstrapper.warnings))
        self.assertNotIn("template_cleanup", bootstrapper.done)

    def test_missing_manifest_skips_cleanup_without_warning(self) -> None:
        (self.environment.root / ".github" / "template_manifest.json").unlink()
        bootstrapper, gh = self.run_cleanup(is_template="false")
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertEqual([], bootstrapper.actions)
        self.assertEqual([], bootstrapper.warnings)
        self.assertEqual(0, gh.call_count)
        self.assertNotIn("template_cleanup", bootstrapper.done)

    def test_malformed_manifest_warns_and_keeps_paths(self) -> None:
        manifest_path = self.environment.root / ".github" / "template_manifest.json"
        manifest_path.write_text(
            json.dumps({"../escape": hashlib.sha256(b"").hexdigest()}) + "\n",
            encoding="utf-8",
        )
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(list(TEMPLATE_ONLY), self.environment.remaining())
        self.assertEqual([], bootstrapper.actions)
        self.assertTrue(any("malformed" in warning for warning in bootstrapper.warnings))
        self.assertNotIn("template_cleanup", bootstrapper.done)

    def test_modified_template_test_file_keeps_tests_with_warning(self) -> None:
        (self.environment.root / "tests" / "test_sample.py").write_text(
            "changed\n", encoding="utf-8"
        )
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(["tests"], self.environment.remaining())
        self.assertTrue(any("kept tests" in warning for warning in bootstrapper.warnings))
        self.assertEqual(["removed template-only files: .env.example"], bootstrapper.actions)

    def test_write_template_manifest_regenerates_checked_in_manifest(self) -> None:
        manifest_path = self.environment.root / ".github" / "template_manifest.json"
        manifest_path.unlink()
        completed = subprocess.CompletedProcess(["gh"], 0, "true\n", "")
        with mock.patch.object(bootstrap_repo.Bootstrapper, "gh", return_value=completed):
            bootstrapper = bootstrap_repo.Bootstrapper(auto=True)
            self.assertEqual(0, bootstrapper.write_template_manifest())
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(
            {
                ".env.example": hashlib.sha256(b"KEY=\n").hexdigest(),
                "tests/test_sample.py": hashlib.sha256(b"").hexdigest(),
            },
            data,
        )

    def test_write_template_manifest_dry_run_via_cli_keeps_manifest_bytes(self) -> None:
        manifest_path = self.environment.root / ".github" / "template_manifest.json"
        original = manifest_path.read_bytes()
        (self.environment.root / "tests" / "test_sample.py").write_text(
            "changed\n", encoding="utf-8"
        )
        completed = subprocess.CompletedProcess(["gh"], 0, "true\n", "")
        output = io.StringIO()
        with (
            mock.patch.object(bootstrap_repo.Bootstrapper, "gh", return_value=completed),
            redirect_stdout(output),
        ):
            exit_code = bootstrap_repo.main(["--write-template-manifest", "--dry-run"])
        self.assertEqual(0, exit_code)
        self.assertEqual(original, manifest_path.read_bytes())
        self.assertIn("would write template manifest (2 files)", output.getvalue())

    def test_write_template_manifest_refuses_outside_template_repository(self) -> None:
        manifest_path = self.environment.root / ".github" / "template_manifest.json"
        original = manifest_path.read_bytes()
        cases = (
            subprocess.CompletedProcess(["gh"], 0, "false\n", ""),
            subprocess.CompletedProcess(["gh"], 1, "", "gh: unavailable"),
        )
        for completed in cases:
            with self.subTest(returncode=completed.returncode, stdout=completed.stdout):
                with mock.patch.object(bootstrap_repo.Bootstrapper, "gh", return_value=completed):
                    bootstrapper = bootstrap_repo.Bootstrapper(auto=True)
                    exit_code = bootstrapper.write_template_manifest()
                self.assertEqual(1, exit_code)
                self.assertEqual(original, manifest_path.read_bytes())
                self.assertTrue(
                    any(
                        "refusing to regenerate the template manifest" in warning
                        for warning in bootstrapper.warnings
                    )
                )

    def test_manifest_sync_check_is_skipped_outside_template_repository(self) -> None:
        completed = subprocess.CompletedProcess(["gh"], 0, "false\n", "")
        with mock.patch.object(bootstrap_repo.Bootstrapper, "gh", return_value=completed):
            sync_test = TemplateManifestSyncTest()
            self.assertIsNotNone(sync_test.skip_reason())

    def test_crlf_working_tree_copy_still_removes_template_files(self) -> None:
        (self.environment.root / "tests" / "test_sample.py").write_text(
            "line one\nline two\n", encoding="utf-8"
        )
        (self.environment.root / ".env.example").write_text("KEY=value\n", encoding="utf-8")
        self.environment.write_manifest()
        self.environment.git("add", "--all")
        self.environment.git("commit", "--quiet", "-m", "template files with LF")
        (self.environment.root / "tests" / "test_sample.py").write_bytes(
            b"line one\r\nline two\r\n"
        )
        (self.environment.root / ".env.example").write_bytes(b"KEY=value\r\n")
        bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual([], self.environment.remaining())
        self.assertEqual(
            ["removed template-only files: tests/, .env.example"], bootstrapper.actions
        )
        self.assertEqual([], bootstrapper.warnings)
        self.assertTrue(bootstrapper.done.get("template_cleanup"))

    def test_deletion_failure_warns_and_does_not_mark_done(self) -> None:
        with mock.patch.object(
            bootstrap_repo.shutil, "rmtree", side_effect=OSError("permission denied")
        ):
            bootstrapper, _ = self.run_cleanup(is_template="false")
        self.assertEqual(["tests"], self.environment.remaining())
        self.assertTrue(
            any("could not remove template-only path tests" in w for w in bootstrapper.warnings)
        )
        self.assertEqual(["removed template-only files: .env.example"], bootstrapper.actions)
        self.assertNotIn("template_cleanup", bootstrapper.done)


class TemplateManifestSyncTest(unittest.TestCase):
    def skip_reason(self) -> str | None:
        bootstrapper = bootstrap_repo.Bootstrapper(auto=True, dry_run=True)
        if bootstrapper.template_repository_status() != "true":
            return "template manifest sync check only runs in the template repository"
        return None

    def test_checked_in_manifest_matches_template_files(self) -> None:
        reason = self.skip_reason()
        if reason is not None:
            self.skipTest(reason)
        bootstrapper = bootstrap_repo.Bootstrapper(auto=True, dry_run=True)
        expected = bootstrapper.collect_template_manifest()
        path = ROOT / bootstrap_repo.TEMPLATE_MANIFEST_RELATIVE
        self.assertTrue(path.is_file(), path)
        actual = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            expected, actual, "run `make template-manifest` to refresh the template manifest"
        )


class TemplateCleanupWiringTest(unittest.TestCase):
    def test_full_bootstrap_runs_template_cleanup(self) -> None:
        steps = (
            "step_hooks",
            "step_auto_mode",
            "step_develop",
            "step_repo_settings",
            "step_labels",
            "step_rulesets",
            "step_secrets",
            "step_plugins",
            "save_state",
        )
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(bootstrap_repo.Bootstrapper, "load_state", return_value={})
            )
            mocks = {
                name: stack.enter_context(mock.patch.object(bootstrap_repo.Bootstrapper, name))
                for name in steps
            }
            cleanup = stack.enter_context(
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_template_cleanup")
            )
            stack.enter_context(redirect_stdout(io.StringIO()))
            exit_code = bootstrap_repo.Bootstrapper(auto=True).execute()
        self.assertEqual(0, exit_code)
        self.assertEqual(1, cleanup.call_count)
        self.assertTrue(all(mock_.called for mock_ in mocks.values()))

    def test_partial_modes_do_not_run_template_cleanup(self) -> None:
        cases = ((["--hooks-only"], "step_hooks"), (["--auto-mode-only"], "step_auto_mode"))
        for argv, enabled_step in cases:
            with (
                self.subTest(argv=argv),
                mock.patch.object(bootstrap_repo.Bootstrapper, "load_state", return_value={}),
                mock.patch.object(bootstrap_repo.Bootstrapper, enabled_step),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_template_cleanup") as cleanup,
                redirect_stdout(io.StringIO()),
            ):
                exit_code = bootstrap_repo.main(argv)
            self.assertEqual(0, exit_code)
            cleanup.assert_not_called()


class DerivedRepositoryTestRunnerTest(unittest.TestCase):
    def test_make_test_agent_skips_without_tests_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run(
                ["make", "-s", "-f", str(MAKEFILE_PATH), "test-agent"],
                cwd=tmp,
                text=True,
                capture_output=True,
            )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("no tests/ directory; skipping", result.stdout)

    def test_make_test_agent_still_runs_with_tests_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp) / "tests"
            tests.mkdir()
            (tests / "test_sample.py").write_text(
                "import unittest\n\nclass SampleTest(unittest.TestCase):\n"
                "    def test_passes(self) -> None:\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            result = run(
                ["make", "-s", "-f", str(MAKEFILE_PATH), "test-agent"],
                cwd=tmp,
                text=True,
                capture_output=True,
                env={**os.environ, "PYTHON": sys.executable},
            )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn("no tests/ directory; skipping", result.stdout)
        self.assertIn("Ran 1 test", result.stderr)


if __name__ == "__main__":
    unittest.main()

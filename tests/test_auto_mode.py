from __future__ import annotations

import importlib.util
import io
import json as jsonlib
import os
import shutil
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import run
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PATH = ROOT / ".github" / "bootstrap_repo.py"
AUTO_MODE_PATH = ROOT / "auto-mode.toml"


class ModuleLoader:
    def load(self, name: str, path: Path) -> object:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module


bootstrap_repo = ModuleLoader().load("bootstrap_repo_auto_mode", BOOTSTRAP_PATH)


class AutoModeConfig:
    def __init__(self, path: Path = AUTO_MODE_PATH) -> None:
        self.path = path

    def soft_deny(self) -> list[str]:
        data = tomllib.loads(self.path.read_text(encoding="utf-8"))
        return list(data["auto_mode"]["soft_deny"])

    def hard_deny(self) -> list[str]:
        data = tomllib.loads(self.path.read_text(encoding="utf-8"))
        return list(data["auto_mode"]["hard_deny"])


class AutoModeEnvironment:
    """Throwaway CLAUDE_CONFIG_DIR with helpers to read and write its settings.json."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def settings_path(self) -> Path:
        return self.root / "settings.json"

    def write_settings(self, data: object) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.settings_path().write_text(jsonlib.dumps(data, indent=2), encoding="utf-8")

    def read_settings(self) -> dict:
        return jsonlib.loads(self.settings_path().read_text(encoding="utf-8"))

    def sync(self, *, dry_run: bool = False, rules_file: Path | None = None) -> object:
        target = rules_file or bootstrap_repo.AUTO_MODE_FILE
        with mock.patch.object(bootstrap_repo.Bootstrapper, "load_state", return_value={}):
            bootstrapper = bootstrap_repo.Bootstrapper(auto=True, dry_run=dry_run)
        with (
            mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root)}),
            mock.patch.object(bootstrap_repo, "AUTO_MODE_FILE", target),
        ):
            bootstrapper.step_auto_mode()
        return bootstrapper


class AutoModeSourceTest(unittest.TestCase):
    def test_repository_config_keeps_defaults_first_and_rules_unique(self) -> None:
        rules = AutoModeConfig().soft_deny()
        self.assertEqual("$defaults", rules[0])
        self.assertTrue(all(isinstance(rule, str) and rule.strip() for rule in rules))
        self.assertEqual(len(rules), len(set(rules)))
        self.assertGreaterEqual(len(rules) - 1, 10)
        self.assertLessEqual(len(rules) - 1, 16)

    def test_repository_config_covers_judgment_only_rules(self) -> None:
        text = "\n".join(AutoModeConfig().soft_deny()[1:]).lower()
        for keyword in (
            "concrete implementation",
            "inherit",
            "multiple independent responsibilities",
            "data structure",
            "importlib",
            "business module",
            "adapter",
            "if/else",
            "makefile",
            "model argument",
            "inherit-parent",
        ):
            self.assertIn(keyword, text)


class AutoModeSettingsSyncTest(unittest.TestCase):
    def test_fresh_environment_creates_settings_with_defaults_and_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            result = env.sync()
            self.assertEqual([], result.warnings)
            self.assertTrue(env.settings_path().is_file())
            self.assertEqual(
                AutoModeConfig().soft_deny(), env.read_settings()["autoMode"]["soft_deny"]
            )
            self.assertTrue(result.actions)

    def test_existing_unrelated_settings_and_auto_mode_keys_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.write_settings(
                {
                    "theme": "dark",
                    "autoMode": {"environment": ["$defaults", "Org: Acme"]},
                }
            )
            env.sync()
            written = env.read_settings()
            self.assertEqual("dark", written["theme"])
            self.assertEqual(["$defaults", "Org: Acme"], written["autoMode"]["environment"])
            self.assertEqual(AutoModeConfig().soft_deny(), written["autoMode"]["soft_deny"])

    def test_existing_soft_deny_appends_only_missing_rules_in_order(self) -> None:
        rules = AutoModeConfig().soft_deny()
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.write_settings(
                {"autoMode": {"soft_deny": ["User rule", rules[1], "Another user rule"]}}
            )
            result = env.sync()
            written = env.read_settings()["autoMode"]["soft_deny"]
            self.assertEqual(["User rule", rules[1], "Another user rule", *rules[2:]], written)
            self.assertNotIn("$defaults", written)
            self.assertEqual(len(written), len(set(written)))
            self.assertEqual(1, len(result.actions))

    def test_existing_soft_deny_with_defaults_keeps_existing_order(self) -> None:
        rules = AutoModeConfig().soft_deny()
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.write_settings({"autoMode": {"soft_deny": ["$defaults", rules[1]]}})
            env.sync()
            written = env.read_settings()["autoMode"]["soft_deny"]
            self.assertEqual(["$defaults", rules[1], *rules[2:]], written)

    def test_second_run_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.sync()
            before = env.settings_path().read_text(encoding="utf-8")
            result = env.sync()
            self.assertEqual([], result.actions)
            self.assertEqual([], result.warnings)
            self.assertEqual(before, env.settings_path().read_text(encoding="utf-8"))

    def test_dry_run_reports_would_add_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            result = env.sync(dry_run=True)
            self.assertFalse(env.settings_path().exists())
            self.assertTrue(any("would add" in action for action in result.actions))
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.write_settings({"theme": "dark"})
            before = env.settings_path().read_text(encoding="utf-8")
            result = env.sync(dry_run=True)
            self.assertEqual(before, env.settings_path().read_text(encoding="utf-8"))
            self.assertTrue(any("would add" in action for action in result.actions))

    def test_corrupt_or_invalid_settings_warn_without_rewriting(self) -> None:
        cases = [
            "{not valid json",
            "[]",
            jsonlib.dumps({"autoMode": "not-an-object"}),
            jsonlib.dumps({"autoMode": {"soft_deny": "not-a-list"}}),
            jsonlib.dumps({"autoMode": {"soft_deny": [1, "ok"]}}),
            jsonlib.dumps({"autoMode": {"hard_deny": "not-a-list"}}),
            jsonlib.dumps({"autoMode": {"hard_deny": ["ok", 1]}}),
        ]
        for content in cases:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                env = AutoModeEnvironment(Path(tmp))
                env.root.mkdir(parents=True, exist_ok=True)
                env.settings_path().write_text(content, encoding="utf-8")
                result = env.sync()
                self.assertTrue(result.warnings)
                self.assertEqual(content, env.settings_path().read_text(encoding="utf-8"))

    def test_invalid_rules_config_warns_without_touching_settings(self) -> None:
        cases = [
            "not = [toml",
            '[auto_mode]\nsoft_deny = [1, ""]\n',
            "[other]\nvalue = 1\n",
            '[auto_mode]\nsoft_deny = ["$defaults"]\nhard_deny = ["ok", 2]\n',
            '[auto_mode]\nsoft_deny = ["$defaults"]\nhard_deny = "bad"\n',
        ]
        for content in cases:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                env = AutoModeEnvironment(Path(tmp))
                config = Path(tmp) / "auto-mode.toml"
                config.write_text(content, encoding="utf-8")
                result = env.sync(rules_file=config)
                self.assertTrue(result.warnings)
                self.assertFalse(env.settings_path().exists())

    def test_undecodable_settings_warns_and_leaves_bytes_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.root.mkdir(parents=True, exist_ok=True)
            raw = b'{"theme": "caf\xe9"}\n'
            env.settings_path().write_bytes(raw)
            result = env.sync()
            self.assertTrue(any("could not read" in warning for warning in result.warnings))
            self.assertEqual([], result.actions)
            self.assertEqual(raw, env.settings_path().read_bytes())

    def test_undecodable_rules_config_warns_without_touching_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            config = Path(tmp) / "auto-mode.toml"
            config.write_bytes(b'[auto_mode]\nsoft_deny = ["\xff"]\n')
            result = env.sync(rules_file=config)
            self.assertTrue(
                any("could not read auto mode rules" in warning for warning in result.warnings)
            )
            self.assertFalse(env.settings_path().exists())

    def test_unencodable_settings_surrogate_warns_and_leaves_bytes_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.root.mkdir(parents=True, exist_ok=True)
            raw = b'{"theme": "dark", "note": "\\ud800"}\n'
            env.settings_path().write_bytes(raw)
            result = env.sync()
            self.assertTrue(any("could not write" in warning for warning in result.warnings))
            self.assertEqual([], result.actions)
            self.assertEqual(raw, env.settings_path().read_bytes())
            self.assertEqual([env.settings_path()], list(env.root.iterdir()))

    def test_execute_with_undecodable_settings_warns_without_raising(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.root.mkdir(parents=True, exist_ok=True)
            raw = b'{"theme": "caf\xe9"}\n'
            env.settings_path().write_bytes(raw)
            with (
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(env.root)}),
                mock.patch.object(bootstrap_repo.Bootstrapper, "load_state", return_value={}),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_hooks"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_develop"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_repo_settings"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_labels"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_rulesets"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_secrets"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_plugins"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "step_template_cleanup"),
                mock.patch.object(bootstrap_repo.Bootstrapper, "save_state"),
            ):
                output = io.StringIO()
                with redirect_stdout(output):
                    exit_code = bootstrap_repo.Bootstrapper(auto=True).execute()
            self.assertEqual(0, exit_code)
            self.assertIn("could not read", output.getvalue())
            self.assertEqual(raw, env.settings_path().read_bytes())

    def test_successful_write_replaces_settings_without_leaving_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            result = env.sync()
            self.assertEqual([], result.warnings)
            self.assertEqual([env.settings_path()], list(env.root.iterdir()))

    def test_failed_atomic_replace_warns_and_leaves_settings_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.write_settings({"theme": "dark"})
            before = env.settings_path().read_bytes()
            with mock.patch.object(
                bootstrap_repo.os, "replace", side_effect=OSError("simulated write failure")
            ):
                result = env.sync()
            self.assertTrue(any("could not write" in warning for warning in result.warnings))
            self.assertEqual([], result.actions)
            self.assertEqual(before, env.settings_path().read_bytes())
            self.assertEqual([env.settings_path()], list(env.root.iterdir()))

    def test_symlinked_settings_updates_target_and_preserves_link_and_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = AutoModeEnvironment(root / "claude")
            dotfiles = root / "dotfiles"
            dotfiles.mkdir()
            target = dotfiles / "settings.json"
            target.write_text(jsonlib.dumps({"theme": "dark"}, indent=2), encoding="utf-8")
            target.chmod(0o640)
            env.root.mkdir(parents=True)
            env.settings_path().symlink_to(os.path.relpath(target, env.root))
            result = env.sync()
            self.assertEqual([], result.warnings)
            self.assertTrue(env.settings_path().is_symlink())
            self.assertEqual(target.resolve(), env.settings_path().resolve())
            written = jsonlib.loads(target.read_text(encoding="utf-8"))
            self.assertEqual("dark", written["theme"])
            self.assertEqual(AutoModeConfig().soft_deny(), written["autoMode"]["soft_deny"])
            self.assertEqual(0o640, target.stat().st_mode & 0o777)
            self.assertEqual([target], list(dotfiles.iterdir()))
            self.assertTrue(result.actions)

    def test_config_change_appends_new_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            config = Path(tmp) / "auto-mode.toml"
            config.write_text(
                '[auto_mode]\nsoft_deny = ["$defaults", "Rule A"]\n', encoding="utf-8"
            )
            env.sync(rules_file=config)
            self.assertEqual(["$defaults", "Rule A"], env.read_settings()["autoMode"]["soft_deny"])
            config.write_text(
                '[auto_mode]\nsoft_deny = ["$defaults", "Rule A", "Rule B"]\n', encoding="utf-8"
            )
            result = env.sync(rules_file=config)
            self.assertEqual(
                ["$defaults", "Rule A", "Rule B"],
                env.read_settings()["autoMode"]["soft_deny"],
            )
            self.assertTrue(result.actions)

    def test_auto_mode_only_cli_syncs_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            with (
                mock.patch.object(bootstrap_repo.Bootstrapper, "load_state", return_value={}),
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(env.root)}),
            ):
                output = io.StringIO()
                with redirect_stdout(output):
                    exit_code = bootstrap_repo.main(["--auto-mode-only"])
            self.assertEqual(0, exit_code)
            self.assertIn("added", output.getvalue())
            self.assertTrue(env.settings_path().is_file())

    def test_make_auto_mode_target_syncs_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            result = run(
                ["make", "-s", "auto-mode"],
                cwd=ROOT,
                env={**os.environ, "CLAUDE_CONFIG_DIR": str(env.root)},
                text=True,
                capture_output=True,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertTrue(env.settings_path().is_file())
            self.assertEqual(
                AutoModeConfig().soft_deny(), env.read_settings()["autoMode"]["soft_deny"]
            )


class AutoModeHardDenyTest(unittest.TestCase):
    def test_repository_hard_deny_rules_are_official_shape_and_cover_both_boundaries(self) -> None:
        rules = AutoModeConfig().hard_deny()
        self.assertEqual("$defaults", rules[0])
        self.assertEqual(len(rules), len(set(rules)))
        self.assertEqual(2, len(rules) - 1)
        worktree_rule, write_rule = rules[1], rules[2]
        for needle in ("isolation=\"worktree\"", "merger", "integration worktree", "Explore"):
            self.assertIn(needle, worktree_rule)
        for needle in ("git repository", "linked git worktree", "TMPDIR", "project directory"):
            self.assertIn(needle, write_rule)

    def test_hard_deny_syncs_with_defaults_and_preserves_existing_entries(self) -> None:
        rules = AutoModeConfig().hard_deny()[1:]
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.write_settings(
                {"autoMode": {"hard_deny": ["Org hard rule"], "allow": ["Keep allow"]}}
            )
            result = env.sync()
            self.assertEqual([], result.warnings)
            written = env.read_settings()["autoMode"]
            self.assertEqual(["Org hard rule", *rules], written["hard_deny"])
            self.assertEqual(["Keep allow"], written["allow"])
            self.assertEqual(AutoModeConfig().soft_deny(), written["soft_deny"])
            before = env.settings_path().read_text(encoding="utf-8")
            second = env.sync()
            self.assertEqual([], second.actions)
            self.assertEqual(before, env.settings_path().read_text(encoding="utf-8"))

    def test_soft_deny_only_config_does_not_create_hard_deny_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            config = Path(tmp) / "auto-mode.toml"
            config.write_text(
                '[auto_mode]\nsoft_deny = ["$defaults", "Only soft"]\n', encoding="utf-8"
            )
            env.sync(rules_file=config)
            self.assertNotIn("hard_deny", env.read_settings()["autoMode"])

    def test_make_auto_mode_target_syncs_hard_deny(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run(
                ["make", "-s", "auto-mode"],
                cwd=ROOT,
                env={**os.environ, "CLAUDE_CONFIG_DIR": tmp},
                text=True,
                capture_output=True,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            written = jsonlib.loads((Path(tmp) / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(AutoModeConfig().hard_deny(), written["autoMode"]["hard_deny"])

    def test_hard_deny_dry_run_and_existing_defaults_position_respected(self) -> None:
        rules = AutoModeConfig().hard_deny()[1:]
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            env.write_settings({"autoMode": {"hard_deny": ["User rule", "$defaults"]}})
            dry = env.sync(dry_run=True)
            hard_after_dry = env.read_settings()["autoMode"]["hard_deny"]
            self.assertEqual(["User rule", "$defaults"], hard_after_dry)
            self.assertTrue(any("would add" in action for action in dry.actions))
            env.sync()
            written = env.read_settings()["autoMode"]["hard_deny"]
            self.assertEqual(["User rule", "$defaults", *rules], written)

    @unittest.skipUnless(shutil.which("claude"), "claude CLI not installed")
    def test_real_claude_cli_reads_synced_hard_deny_from_user_settings(self) -> None:
        claude_bin = shutil.which("claude")
        self.assertIsNotNone(claude_bin)
        with tempfile.TemporaryDirectory() as tmp:
            env = AutoModeEnvironment(Path(tmp))
            synced = env.sync()
            self.assertEqual([], synced.warnings)
            probe = run(
                [str(claude_bin), "auto-mode", "config"],
                env={**os.environ, "CLAUDE_CONFIG_DIR": tmp},
                text=True,
                capture_output=True,
                timeout=30,
                check=True,
            )
            effective = jsonlib.loads(probe.stdout)
            for rule in AutoModeConfig().hard_deny()[1:]:
                self.assertIn(rule, effective["hard_deny"])


if __name__ == "__main__":
    unittest.main()

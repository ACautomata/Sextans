from __future__ import annotations

import fnmatch
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlparse

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS / "ci.yml"
CLAUDE_WORKFLOW = WORKFLOWS / "claude.yml"
COMMIT_SHA_ACTION_REF = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


class TestCiWorkflows:
    def load_workflow(self, path: Path) -> dict[str, Any]:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        return data

    def triggers(self, workflow: dict[str, Any]) -> dict[str, Any]:
        # PyYAML parses the YAML 1.1 key `on` as boolean True.
        value = workflow.get("on", workflow.get(True))
        assert isinstance(value, dict)
        return value

    def job_runs(self, job: dict[str, Any]) -> str:
        return "\n".join(str(step.get("run", "")) for step in job.get("steps", []))

    def test_pr_gate_workflow_filters_by_path_and_runs_required_layers(self) -> None:
        workflow = self.load_workflow(CI_WORKFLOW)
        assert "pull_request" in self.triggers(workflow)
        jobs = workflow["jobs"]
        required = {
            "changes",
            "python-lint",
            "contracts",
            "control-plane-api",
            "agent-runtime",
            "mcp-services",
            "evals",
            "coverage",
            "web",
            "e2e-smoke",
        }
        assert required.issubset(jobs)

        changes_steps = jobs["changes"]["steps"]
        filter_steps = [
            step
            for step in changes_steps
            if str(step.get("uses", "")).startswith("dorny/paths-filter")
        ]
        assert filter_steps, "PR gate must filter affected paths"
        filters = filter_steps[0]["with"]["filters"]
        for area in (
            "python",
            "contracts",
            "control_plane",
            "agent_runtime",
            "mcp",
            "evals",
            "web",
        ):
            assert f"{area}:" in filters
        assert "services/control-plane/**" in filters
        assert "services/agent-runtime/**" in filters
        assert "services/mcp/**" in filters
        assert "apps/web/**" in filters

        for name in required - {"changes"}:
            condition = str(jobs[name].get("if", ""))
            assert "needs.changes.outputs." in condition, f"{name} must be path-filtered"

        assert "ruff check" in self.job_runs(jobs["python-lint"])
        assert "packages/contracts" in self.job_runs(jobs["contracts"])
        assert "services/control-plane" in self.job_runs(jobs["control-plane-api"])
        assert "services/agent-runtime" in self.job_runs(jobs["agent-runtime"])
        assert "services/mcp" in self.job_runs(jobs["mcp-services"])
        assert "sextans-evals validate" in self.job_runs(jobs["evals"])
        assert "packages/evals" in self.job_runs(jobs["evals"])
        assert {"postgres", "redis"}.issubset(jobs["control-plane-api"]["services"])
        assert "redis" in jobs["agent-runtime"]["services"]

        coverage_run = self.job_runs(jobs["coverage"])
        assert "--cov" in coverage_run
        assert "--cov-fail-under=70" in coverage_run

        web_run = self.job_runs(jobs["web"])
        for command in ("pnpm lint", "pnpm typecheck", "pnpm test", "pnpm build"):
            assert command in web_run

        smoke_run = self.job_runs(jobs["e2e-smoke"])
        assert "playwright install" in smoke_run
        assert "pnpm e2e:smoke" in smoke_run

    def test_python_filter_matches_deploy_files_so_deploy_only_prs_run_tests(self) -> None:
        workflow = self.load_workflow(CI_WORKFLOW)
        changes_steps = workflow["jobs"]["changes"]["steps"]
        filter_steps = [
            step
            for step in changes_steps
            if str(step.get("uses", "")).startswith("dorny/paths-filter")
        ]
        filters = yaml.safe_load(filter_steps[0]["with"]["filters"])
        python_patterns = filters["python"]

        for path in (
            "deploy/offline/healthcheck.py",
            "deploy/offline/tests/test_service_port_consistency.py",
            "deploy/compose/nginx/nginx.conf",
            "docker-compose.yml",
            ".env.example",
            "Makefile",
        ):
            assert any(
                fnmatch.fnmatchcase(path, pattern) for pattern in python_patterns
            ), f"{path} must trigger the python filter (and therefore deploy tests)"

        coverage = workflow["jobs"]["coverage"]
        assert "needs.changes.outputs.python" in str(coverage.get("if", ""))
        assert "uv run pytest" in self.job_runs(coverage)

    def test_coverage_config_enforces_core_module_minimum(self) -> None:
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        assert "[tool.coverage.run]" in pyproject
        assert "[tool.coverage.report]" in pyproject
        assert "fail_under = 70" in pyproject
        for core in (
            "services/agent-runtime/runtime/app",
            "services/control-plane/application",
            "packages/contracts/src/sextans/contracts",
            "packages/llm-provider/src/sextans/llm/provider",
            "packages/evals/src/sextans/evals",
        ):
            assert core in pyproject

    def test_eval_reports_and_playwright_artifacts_are_gitignored(self) -> None:
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for entry in (
            "evals/reports/",
            "apps/web/playwright-report/",
            "apps/web/test-results/",
            ".coverage",
            "htmlcov/",
            "coverage.xml",
        ):
            assert entry in gitignore
        committed = subprocess.run(
            ["git", "ls-files", "--", "evals/reports"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert committed == [], "eval reports must not be committed to git"

    def test_playwright_e2e_setup_and_smoke_subset_exist(self) -> None:
        web = REPO_ROOT / "apps" / "web"
        config = (web / "playwright.config.ts").read_text(encoding="utf-8")
        assert "testMatch" in config and ".e2e.ts" in config
        assert "mock-api.mjs" in config
        assert (web / "e2e" / "mock-api.mjs").is_file()
        smoke = (web / "e2e" / "key-path.e2e.ts").read_text(encoding="utf-8")
        assert "@smoke" in smoke
        for step in ("登录", "自动审核", "确认", "交接", "配方筛查", "只读"):
            assert step in smoke
        package_json = (web / "package.json").read_text(encoding="utf-8")
        assert "@playwright/test" in package_json
        assert "e2e:smoke" in package_json

    def test_makefile_and_readme_document_eval_and_ci_commands(self) -> None:
        makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        for recipe in (
            "evals:",
            "evals-validate:",
            "coverage:",
            "e2e:",
            "e2e-smoke:",
        ):
            assert recipe in makefile
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        assert "sextans-evals run" in readme
        assert "pnpm e2e:smoke" in readme
        assert "evals/reports/" in readme

    def test_makefile_and_readme_document_native_protocol_comparison(self) -> None:
        makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        for recipe in ("evals-native:", "evals-legacy:", "evals-compare:"):
            assert recipe in makefile
        default_recipe = makefile.split("evals:", 1)[1].split("\n\n", 1)[0]
        assert "--protocol legacy_json" in default_recipe
        assert "--protocol native" in default_recipe
        assert "evals/reports/native" in makefile
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        assert "--protocol native" in readme
        assert "tool_protocol" in readme
        assert "make evals-compare" in readme
        assert "evals/reports/native" in readme
        assert "Nightly" in readme

    def test_claude_workflow_pins_actions_to_commit_sha(self) -> None:
        workflow = self.load_workflow(CLAUDE_WORKFLOW)
        uses = [
            str(step.get("uses", ""))
            for job in workflow["jobs"].values()
            for step in job.get("steps", [])
            if step.get("uses")
        ]
        assert any(item.startswith("ACautomata/claude-code-action@") for item in uses)
        for item in uses:
            assert not item.endswith("@main"), f"{item} must not follow upstream main"
            assert COMMIT_SHA_ACTION_REF.match(item), (
                f"{item} must be pinned to a 40-char commit SHA"
            )

    def test_claude_workflow_uses_minimal_permissions(self) -> None:
        workflow = self.load_workflow(CLAUDE_WORKFLOW)
        permissions = workflow["jobs"]["claude"]["permissions"]
        assert permissions == {
            "contents": "write",
            "pull-requests": "write",
            "issues": "write",
            "actions": "read",
        }
        assert "id-token" not in permissions

    def test_claude_workflow_allows_read_only_issue_access(self) -> None:
        workflow = self.load_workflow(CLAUDE_WORKFLOW)
        action = next(
            step
            for step in workflow["jobs"]["claude"]["steps"]
            if str(step.get("uses", "")).startswith("ACautomata/claude-code-action@")
        )
        config = action["with"]
        claude_args = str(config["claude_args"])
        for tool in (
            "Bash(gh issue view:*)",
            "mcp__github__get_issue",
            "mcp__github__get_issue_comments",
            "mcp__github__list_issues",
        ):
            assert tool in claude_args
        assert "allowed_non_write_users" not in config


WORKFLOW_POLICY_DOC = REPO_ROOT / "docs" / "agents" / "ci-actions.md"
USES_LINE = re.compile(
    r"^\s*(?:-\s*)?uses:\s*(?P<ref>\S+)(?:\s+#\s*(?P<comment>.*?))?\s*$"
)
PINNED_ACTION_REF = re.compile(r"^(?P<repo>[\w.-]+/[\w.-]+)@(?P<sha>[0-9a-f]{40})$")
RELEASE_VERSION_COMMENT = re.compile(r"^v\d+\.\d+\.\d+$")
ACTION_REF_IN_DOC = re.compile(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}")
ACTION_COMMENT_EXCEPTIONS = {"ACautomata/claude-code-action": "main"}


class TestWorkflowActionPolicy:
    def workflow_files(self) -> list[Path]:
        return sorted(WORKFLOWS.glob("*.yml"))

    def load_workflow(self, path: Path) -> dict[str, Any]:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        return data

    def pinned_actions(self) -> list[tuple[Path, str, str, str]]:
        entries: list[tuple[Path, str, str, str]] = []
        for path in self.workflow_files():
            for line in path.read_text(encoding="utf-8").splitlines():
                match = USES_LINE.match(line)
                if match is None:
                    continue
                comment = (match.group("comment") or "").strip()
                entries.append((path, match.group("ref"), comment, line.strip()))
        assert entries, "expected at least one action reference in .github/workflows"
        return entries

    def test_every_workflow_action_is_pinned_to_a_full_commit_sha(self) -> None:
        for path, ref, _comment, line in self.pinned_actions():
            assert PINNED_ACTION_REF.match(ref), (
                f"{path.name}: action must be pinned to a 40-char commit SHA, "
                f"not a tag or branch: {line}"
            )

    def test_every_pinned_action_records_its_source_version(self) -> None:
        for path, ref, comment, line in self.pinned_actions():
            pinned = PINNED_ACTION_REF.match(ref)
            assert pinned is not None, f"{path.name}: {line}"
            repo = pinned.group("repo")
            if repo in ACTION_COMMENT_EXCEPTIONS:
                expected = ACTION_COMMENT_EXCEPTIONS[repo]
                assert comment == expected, (
                    f"{path.name}: {repo} version comment must be #{expected}: {line}"
                )
            else:
                assert RELEASE_VERSION_COMMENT.match(comment), (
                    f"{path.name}: pinned action needs a `# vX.Y.Z` version comment: {line}"
                )

    def test_action_policy_doc_records_every_pinned_version_and_sha(self) -> None:
        assert WORKFLOW_POLICY_DOC.is_file(), (
            "workflow action pinning policy must be documented in docs/agents/ci-actions.md"
        )
        text = WORKFLOW_POLICY_DOC.read_text(encoding="utf-8")
        documented = set(ACTION_REF_IN_DOC.findall(text))
        pinned: dict[str, str] = {}
        for path, ref, comment, line in self.pinned_actions():
            parsed = PINNED_ACTION_REF.match(ref)
            assert parsed is not None, f"{path.name}: {line}"
            key = f"{parsed.group('repo')}@{parsed.group('sha')}"
            assert pinned.get(key, comment) == comment, (
                f"{path.name}: conflicting version comments for {key}"
            )
            pinned[key] = comment
        missing = sorted(set(pinned) - documented)
        stale = sorted(documented - set(pinned))
        assert not missing, f"pinned actions missing from ci-actions.md: {missing}"
        assert not stale, f"stale action references in ci-actions.md: {stale}"
        lines = text.splitlines()
        for key, comment in pinned.items():
            row = next(line for line in lines if key in line)
            assert comment in row, (
                f"ci-actions.md row for {key} must record source version {comment!r}: {row}"
            )
        assert "例外" in text
        assert "ACautomata/claude-code-action" in text

    def test_workflows_keep_minimal_declared_permissions(self) -> None:
        expected = {
            "ci.yml": {
                "top": {"contents": "read", "pull-requests": "read"},
                "jobs": {},
            },
            "git-flow-lint.yml": {
                "top": {"contents": "read"},
                "jobs": {},
            },
            "issue-branch-lifecycle.yml": {
                "top": {"contents": "write", "issues": "write", "pull-requests": "read"},
                "jobs": {},
            },
            "claude.yml": {
                "top": {},
                "jobs": {
                    "claude": {
                        "contents": "write",
                        "pull-requests": "write",
                        "issues": "write",
                        "actions": "read",
                    }
                },
            },
            "ai-review.yml": {
                "top": {},
                "jobs": {
                    "prepare": {"contents": "read", "issues": "write", "pull-requests": "write"},
                    "review": {"contents": "read", "issues": "read", "pull-requests": "read"},
                    "publish": {"contents": "read", "issues": "write", "pull-requests": "write"},
                },
            },
        }
        actual_files = {path.name for path in self.workflow_files()}
        assert actual_files == set(expected), (
            "new or removed workflows must update the permission policy test"
        )
        for name, spec in expected.items():
            workflow = self.load_workflow(WORKFLOWS / name)
            top = workflow.get("permissions")
            assert top == spec["top"], (
                f"{name}: top-level permissions must stay {spec['top']}, got {top}"
            )
            jobs = workflow["jobs"]
            for job_name in spec["jobs"]:
                assert job_name in jobs, f"{name}: expected job {job_name}"
            for job_name, job in jobs.items():
                declared = job.get("permissions")
                if job_name in spec["jobs"]:
                    assert declared == spec["jobs"][job_name], (
                        f"{name}:{job_name} permissions must stay "
                        f"{spec['jobs'][job_name]}, got {declared}"
                    )
                else:
                    assert declared is None, (
                        f"{name}:{job_name} must inherit the top-level permissions "
                        f"instead of declaring {declared}"
                    )
            permission_maps = [top or {}]
            permission_maps += [job.get("permissions") or {} for job in jobs.values()]
            for permission_map in permission_maps:
                assert "id-token" not in permission_map, f"{name}: id-token must stay disabled"
                assert "write-all" not in permission_map, f"{name}: write-all is forbidden"
                assert "read-all" not in permission_map, f"{name}: read-all is forbidden"

    def test_ai_review_skips_release_prs_to_main(self) -> None:
        workflow = self.load_workflow(WORKFLOWS / "ai-review.yml")
        condition = " ".join(str(workflow["jobs"]["prepare"]["if"]).split())
        assert "github.event.pull_request.base.ref == 'main'" in condition
        assert "startsWith(github.event.pull_request.head.ref, 'release/')" in condition

    def test_workflow_changes_run_the_workflow_policy_tests(self) -> None:
        workflow = self.load_workflow(CI_WORKFLOW)
        changes = workflow["jobs"]["changes"]
        filter_step = next(
            step for step in changes["steps"] if str(step.get("uses", "")).startswith("dorny/")
        )
        filters = yaml.safe_load(filter_step["with"]["filters"])
        assert ".github/workflows/**" in filters["evals"], (
            "workflow edits must trigger the job that runs packages/evals tests"
        )
        assert "evals" in changes["outputs"]
        evals_job = workflow["jobs"]["evals"]
        assert "needs.changes.outputs.evals" in str(evals_job.get("if", ""))
        run = "\n".join(str(step.get("run", "")) for step in evals_job.get("steps", []))
        assert "packages/evals" in run


class TestMcpTestDatabasePortConfig:
    def load_module(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rel_path: str,
        module_name: str,
    ) -> ModuleType:
        path = REPO_ROOT / rel_path
        spec = importlib.util.spec_from_file_location(module_name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, module_name, module)
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize(
        "service",
        [
            "compound-library",
            "experiment-templates",
            "formulation-rules",
            "molecule-properties",
        ],
    )
    def test_mcp_conftest_dsns_follow_postgres_port(
        self, monkeypatch: pytest.MonkeyPatch, service: str
    ) -> None:
        conftest_rel = f"services/mcp/{service}/tests/conftest.py"
        slug = service.replace("-", "_")

        monkeypatch.setenv("POSTGRES_PORT", "55432")
        custom = self.load_module(monkeypatch, conftest_rel, f"{slug}_conftest_port_custom")
        assert "port=55432" in custom.ADMIN_DSN
        assert urlparse(custom.TEST_DATABASE_URL).port == 55432
        if service != "molecule-properties":
            assert "port=55432" in custom.DatabaseHarness().dsn()

        monkeypatch.delenv("POSTGRES_PORT")
        default = self.load_module(monkeypatch, conftest_rel, f"{slug}_conftest_port_default")
        assert "port=5432" in default.ADMIN_DSN
        assert urlparse(default.TEST_DATABASE_URL).port == 5432
        if service != "molecule-properties":
            assert "port=5432" in default.DatabaseHarness().dsn()

    def test_knowledge_dsns_follow_postgres_port(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tests_dir = REPO_ROOT / "services/mcp/knowledge/tests"
        support_rel = "services/mcp/knowledge/tests/knowledge_support.py"
        conftest_rel = "services/mcp/knowledge/tests/conftest.py"
        monkeypatch.syspath_prepend(str(tests_dir))

        monkeypatch.setenv("POSTGRES_PORT", "55432")
        custom_support = self.load_module(
            monkeypatch, support_rel, "knowledge_support_custom_port"
        )
        monkeypatch.setitem(sys.modules, "knowledge_support", custom_support)
        custom = self.load_module(
            monkeypatch, conftest_rel, "knowledge_conftest_custom_port"
        )
        for module in (custom_support, custom):
            assert "port=55432" in module.ADMIN_DSN
            assert urlparse(module.TEST_DATABASE_URL).port == 55432
            assert "port=55432" in module.TEST_CONNINFO

        monkeypatch.delenv("POSTGRES_PORT")
        default_support = self.load_module(
            monkeypatch, support_rel, "knowledge_support_default_port"
        )
        monkeypatch.setitem(sys.modules, "knowledge_support", default_support)
        default = self.load_module(
            monkeypatch, conftest_rel, "knowledge_conftest_default_port"
        )
        for module in (default_support, default):
            assert "port=5432" in module.ADMIN_DSN
            assert urlparse(module.TEST_DATABASE_URL).port == 5432
            assert "port=5432" in module.TEST_CONNINFO

    def test_non_shared_port_jobs_match_published_ports_and_step_env(self) -> None:
        workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
        jobs = workflow["jobs"]
        for name in ("control-plane-api", "agent-runtime", "coverage"):
            job = jobs[name]
            pg_port = str(job["services"]["postgres"]["ports"][0]).split(":", 1)[0]
            redis_port = str(job["services"]["redis"]["ports"][0]).split(":", 1)[0]
            assert int(pg_port) != 5432, f"{name} must keep non-shared PostgreSQL port"
            assert int(redis_port) != 6379, f"{name} must keep non-shared Redis port"
            test_steps = [
                step
                for step in job["steps"]
                if "pytest" in str(step.get("run", ""))
            ]
            assert test_steps, f"{name} must run pytest"
            for step in test_steps:
                env = step["env"]
                assert str(env["POSTGRES_PORT"]) == pg_port
                assert urlparse(env["DATABASE_URL"]).port == int(pg_port)
                assert urlparse(env["REDIS_URL"]).port == int(redis_port)

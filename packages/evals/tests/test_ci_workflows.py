from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS / "ci.yml"
NIGHTLY_WORKFLOW = WORKFLOWS / "nightly.yml"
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

    def test_nightly_workflow_runs_full_stack_full_e2e_and_evals(self) -> None:
        workflow = self.load_workflow(NIGHTLY_WORKFLOW)
        workflow_triggers = self.triggers(workflow)
        assert "schedule" in workflow_triggers
        assert "workflow_dispatch" in workflow_triggers
        jobs = workflow["jobs"]
        assert {"full-stack-integration", "e2e-full", "evals"}.issubset(jobs)

        integration_run = self.job_runs(jobs["full-stack-integration"])
        assert "docker compose up" in integration_run
        assert "uv run pytest" in integration_run
        assert "docker compose down" in integration_run

        e2e_run = self.job_runs(jobs["e2e-full"])
        assert "playwright install" in e2e_run
        assert "pnpm e2e" in e2e_run

        eval_job = jobs["evals"]
        eval_run = self.job_runs(eval_job)
        assert "sextans-evals run" in eval_run
        assert "sextans-evals publish" in eval_run
        uses = [str(step.get("uses", "")) for step in eval_job["steps"]]
        assert any(item.startswith("actions/upload-artifact") for item in uses)
        upload_steps = [
            step
            for step in eval_job["steps"]
            if str(step.get("uses", "")).startswith("actions/upload-artifact")
        ]
        assert "evals/reports/" in str(upload_steps[0].get("with", {}).get("path", ""))

    def test_nightly_publish_tag_is_unique_per_run(self) -> None:
        workflow = self.load_workflow(NIGHTLY_WORKFLOW)
        eval_run = self.job_runs(workflow["jobs"]["evals"])
        tag_lines = [
            line.strip() for line in eval_run.splitlines() if line.strip().startswith("TAG=")
        ]
        assert len(tag_lines) == 1
        assert "GITHUB_RUN_ID" in tag_lines[0] or "GITHUB_RUN_ATTEMPT" in tag_lines[0]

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
            "evals-publish",
            "coverage:",
            "e2e:",
            "e2e-smoke:",
        ):
            assert recipe in makefile
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        assert "sextans-evals run" in readme
        assert "sextans-evals publish" in readme
        assert "pnpm e2e:smoke" in readme
        assert "evals/reports/" in readme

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

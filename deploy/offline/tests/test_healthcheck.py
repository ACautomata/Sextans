from __future__ import annotations

import json

from offline.healthcheck import ComposeHealthCheck, ComposeHealthWaiter

EXPECTED = ["postgres", "redis", "control-plane", "web"]


class ComposePsResult:
    stdout = ""


class RecordingComposeRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run(self, command, **kwargs):
        self.calls.append(command)
        return ComposePsResult()


class TestComposeHealthCheck:
    def test_compose_health_check_accepts_healthy_running_and_completed_services(self) -> None:
        payload = json.dumps(
            [
                {"Service": "postgres", "State": "running", "Health": "healthy"},
                {"Service": "redis", "State": "running", "Health": "healthy"},
                {"Service": "control-plane", "State": "running", "Health": "healthy"},
                {"Service": "web", "State": "running", "Health": "healthy"},
                {"Service": "minio-init", "State": "exited", "ExitCode": 0, "Health": ""},
            ]
        )
        healthy, problems = ComposeHealthCheck(EXPECTED).evaluate(payload)
        assert healthy is True
        assert problems == []

    def test_compose_health_check_reports_unhealthy_and_missing_services(self) -> None:
        payload = json.dumps(
            [
                {"Service": "postgres", "State": "running", "Health": "starting"},
                {"Service": "redis", "State": "running", "Health": "unhealthy"},
                {"Service": "control-plane", "State": "running", "Health": "healthy"},
            ]
        )
        healthy, problems = ComposeHealthCheck(EXPECTED).evaluate(payload)
        assert healthy is False
        assert any("postgres" in problem for problem in problems)
        assert any("redis" in problem for problem in problems)
        assert any("web" in problem for problem in problems)

    def test_compose_health_check_accepts_newline_delimited_json(self) -> None:
        lines = "\n".join(
            json.dumps({"Service": service, "State": "running", "Health": "healthy"})
            for service in EXPECTED
        )
        healthy, problems = ComposeHealthCheck(EXPECTED).evaluate(lines)
        assert healthy is True
        assert problems == []

    def test_compose_health_check_fails_on_nonzero_exit(self) -> None:
        payload = json.dumps(
            [
                {"Service": "postgres", "State": "exited", "ExitCode": 1, "Health": ""},
                {"Service": "redis", "State": "running", "Health": "healthy"},
                {"Service": "control-plane", "State": "running", "Health": "healthy"},
                {"Service": "web", "State": "running", "Health": "healthy"},
            ]
        )
        healthy, problems = ComposeHealthCheck(EXPECTED).evaluate(payload)
        assert healthy is False
        assert any("postgres" in problem for problem in problems)

    def test_compose_health_waiter_explicitly_selects_the_isolated_project(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("COMPOSE_PROJECT_NAME", "issue124-isolated")
        monkeypatch.setenv("COMPOSE_FILE", "/isolated/install/docker-compose.yml")
        runner = RecordingComposeRunner()
        monkeypatch.setattr("offline.healthcheck.subprocess.run", runner.run)
        ComposeHealthWaiter._compose_ps()
        assert runner.calls == [
            [
                "docker",
                "compose",
                "-p",
                "issue124-isolated",
                "-f",
                "/isolated/install/docker-compose.yml",
                "ps",
                "--format",
                "json",
            ]
        ]

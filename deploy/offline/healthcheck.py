from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from collections.abc import Callable

DEFAULT_SERVICES = [
    "operations-exporter",
    "postgres",
    "redis",
    "minio",
    "compound-library",
    "molecule-properties",
    "knowledge",
    "formulation-rules",
    "experiment-templates",
    "memory",
    "numerics",
    "planning",
    "solver-worker",
    "collaboration",
    "agent-runtime",
    "control-plane",
    "control-plane-celery-worker",
    "control-plane-celery-beat",
    "control-plane-consumer",
    "control-plane-outbox-relay",
    "knowledge-ingest",
    "web",
]


class ComposeHealthCheck:
    """Evaluates `docker compose ps --format json` output against expected services."""

    def __init__(self, expected_services: list[str]) -> None:
        self._expected = expected_services

    @staticmethod
    def parse(ps_output: str) -> dict[str, dict]:
        text = ps_output.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = [json.loads(line) for line in text.splitlines() if line.strip()]
        if isinstance(parsed, dict):
            parsed = [parsed]
        return {str(entry.get("Service")): entry for entry in parsed}

    def evaluate(self, ps_output: str) -> tuple[bool, list[str]]:
        entries = self.parse(ps_output)
        problems: list[str] = []
        for service in self._expected:
            entry = entries.get(service)
            if entry is None:
                problems.append(f"{service}: not found")
                continue
            state = str(entry.get("State", "")).lower()
            health = str(entry.get("Health", "")).lower()
            if state == "running" and health in ("healthy", ""):
                continue
            if state == "exited" and int(entry.get("ExitCode", 1)) == 0:
                continue
            problems.append(
                f"{service}: state={state or 'unknown'} health={health or 'none'}"
            )
        return len(problems) == 0, problems


class ComposeHealthWaiter:
    """Polls compose service health until all expected services are healthy."""

    def __init__(
        self,
        expected_services: list[str],
        timeout_seconds: float = 300.0,
        interval_seconds: float = 5.0,
        runner: Callable[[], str] | None = None,
    ) -> None:
        self._checker = ComposeHealthCheck(expected_services)
        self._timeout = timeout_seconds
        self._interval = interval_seconds
        self._runner = runner or self._compose_ps

    @staticmethod
    def _compose_ps() -> str:
        completed = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                os.environ.get("COMPOSE_PROJECT_NAME", "sextans"),
                "-f",
                os.environ.get("COMPOSE_FILE", "docker-compose.yml"),
                "ps",
                "--format",
                "json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return completed.stdout

    def wait(self) -> int:
        deadline = time.monotonic() + self._timeout
        problems: list[str] = []
        while True:
            try:
                output = self._runner()
            except Exception as exc:
                problems = [f"docker compose ps failed: {exc}"]
            else:
                healthy, problems = self._checker.evaluate(output)
                if healthy:
                    print("all services healthy")
                    return 0
            if time.monotonic() >= deadline:
                print("health check timed out:")
                for problem in problems:
                    print(f"  - {problem}")
                return 1
            time.sleep(self._interval)


class HealthCheckCommand:
    """CLI wrapper around ComposeHealthWaiter for install/upgrade scripts."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="Wait for Sextans compose health")
        parser.add_argument("--timeout", type=float, default=300.0)
        parser.add_argument("--interval", type=float, default=5.0)
        parser.add_argument("--services", default=",".join(DEFAULT_SERVICES))
        args = parser.parse_args(self._argv)
        services = [item.strip() for item in args.services.split(",") if item.strip()]
        return ComposeHealthWaiter(
            services, timeout_seconds=args.timeout, interval_seconds=args.interval
        ).wait()


def main(argv: list[str] | None = None) -> int:
    return HealthCheckCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())

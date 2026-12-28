from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]

MCP_SERVICES = {
    "compound-library": "MCP_COMPOUND_URL",
    "molecule-properties": "MCP_PROPERTIES_URL",
    "knowledge": "MCP_KNOWLEDGE_URL",
    "formulation-rules": "MCP_FORMULATION_URL",
    "experiment-templates": "MCP_TEMPLATES_URL",
    "memory": "MCP_MEMORY_URL",
    "collaboration": "MCP_COLLABORATION_URL",
    "numerics": "MCP_NUMERICS_URL",
    "planning": "MCP_PLANNING_URL",
}


class TestServicePortConsistency:
    def test_mcp_service_ports_agree_across_dockerfile_compose_urls_and_prometheus(self) -> None:
        services = yaml.safe_load(
            (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        )["services"]
        runtime_env = services["agent-runtime"]["environment"]
        prometheus = yaml.safe_load(
            (ROOT / "deploy/monitoring/prometheus.yml").read_text(encoding="utf-8")
        )
        scrape_targets = {
            target.rsplit(":", 1)[0]: target.rsplit(":", 1)[1]
            for scrape in prometheus["scrape_configs"]
            for static in scrape["static_configs"]
            for target in static["targets"]
        }

        for service, url_variable in MCP_SERVICES.items():
            port = str(services[service]["environment"]["PORT"])

            dockerfile = (ROOT / services[service]["build"]["dockerfile"]).read_text(
                encoding="utf-8"
            )
            exposed_ports = re.findall(r"^EXPOSE\s+(\d+)\s*$", dockerfile, re.MULTILINE)
            assert exposed_ports == [port], f"{service} Dockerfile EXPOSE"

            cmd_line = next(
                line for line in dockerfile.splitlines() if line.startswith("CMD ")
            )
            cmd_parts = json.loads(cmd_line.removeprefix("CMD "))
            cmd_text = " ".join(str(part) for part in cmd_parts)
            listen_match = re.search(r"--port\s+\"?([^\s\"]+)\"?", cmd_text)
            assert listen_match is not None, f"{service} Dockerfile CMD has no --port"
            listen_value = listen_match.group(1)
            if listen_value.isdigit():
                listen_port = listen_value
            else:
                env_match = re.search(r"^ENV\s+PORT=(\d+)\s*$", dockerfile, re.MULTILINE)
                default_match = re.fullmatch(r"\$\{PORT(?::-(\d+))?\}", listen_value)
                assert env_match is not None or (
                    default_match is not None and default_match.group(1) is not None
                ), f"{service} Dockerfile listens on unresolved {listen_value}"
                listen_port = (
                    env_match.group(1)
                    if env_match is not None
                    else default_match.group(1)
                )
            assert listen_port == port, f"{service} Dockerfile listens on {listen_port}"

            healthcheck = " ".join(
                str(part) for part in services[service]["healthcheck"]["test"]
            )
            expected_endpoint = "readyz" if service in {"memory", "collaboration"} else "healthz"
            assert f"http://localhost:{port}/{expected_endpoint}" in healthcheck, (
                f"{service} compose healthcheck"
            )

            url_value = runtime_env[url_variable]
            url_match = re.search(r"https?://([a-z0-9-]+):(\d+)(?:/|$)", url_value)
            assert url_match is not None, f"{service} {url_variable} has no host:port"
            assert url_match.group(1) == service, f"{url_variable} service host"
            assert url_match.group(2) == port, f"{url_variable} port"

            assert scrape_targets.get(service) == port, f"{service} prometheus target"

    def test_solver_worker_is_not_mcp_and_exposes_no_host_port(self) -> None:
        assert "solver-worker" not in MCP_SERVICES
        services = yaml.safe_load(
            (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        )["services"]
        worker = services["solver-worker"]
        assert "ports" not in worker
        assert "8016/healthz" in " ".join(str(p) for p in worker["healthcheck"]["test"])

    def test_readme_knowledge_section_matches_compose_port(self) -> None:
        services = yaml.safe_load(
            (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        )["services"]
        port = services["knowledge"]["environment"]["PORT"]
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        assert f"`services/mcp/knowledge` 以 MCP Streamable HTTP（内部端口 {port}" in readme

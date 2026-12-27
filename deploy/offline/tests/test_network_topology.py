from __future__ import annotations

import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

import pytest
import yaml
from upgrade.network_topology import (
    ComposeTopologyParser,
    ComposeVariables,
    NetworkMembership,
    TopologyCommand,
    TopologyComparison,
    TopologyError,
)

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "docker-compose.yml"

LEGACY_COMPOSE = """\
# Pre-0.3.2 compose kept the pinned subnet on the implicit default network and
# attached web to the dynamically allocated edge network.
services:
  web:
    image: sextans-web:${SEXTANS_VERSION:-0.1.0}
    networks: [edge]
  control-plane:
    image: sextans-control-plane:${SEXTANS_VERSION:-0.1.0}
    networks: [edge, internal]

networks:
  default:
    ipam:
      config:
        - subnet: ${COMPOSE_SUBNET:-172.28.0.0/24}
  internal:
    internal: true
  edge:
"""

UPGRADED_COMPOSE = """\
services:
  web:
    image: sextans-web:${SEXTANS_VERSION:-0.1.0}
    networks:
      edge:
        # Static address on the pinned edge subnet.
        ipv4_address: ${WEB_EDGE_IP:-172.28.0.2}
  control-plane:
    image: sextans-control-plane:${SEXTANS_VERSION:-0.1.0}
    networks: [edge, internal]

networks:
  edge:
    ipam:
      config:
        - subnet: ${COMPOSE_SUBNET:-172.28.0.0/24}
          ip_range: ${COMPOSE_IP_RANGE:-172.28.0.128/25}
  internal:
    internal: true
"""

STATIC_COMPOSE_WITHOUT_IP_RANGE = UPGRADED_COMPOSE.replace(
    "          ip_range: ${COMPOSE_IP_RANGE:-172.28.0.128/25}\n", "", 1
)


class TestComposeVariables:
    @pytest.mark.parametrize(
        ("expression", "values", "expected"),
        [
            ("${COMPOSE_SUBNET:-172.28.0.0/24}", {}, "172.28.0.0/24"),
            ("${COMPOSE_SUBNET:-172.28.0.0/24}", {"COMPOSE_SUBNET": ""}, "172.28.0.0/24"),
            ("${COMPOSE_SUBNET:-172.28.0.0/24}", {"COMPOSE_SUBNET": "10.0.0.0/24"}, "10.0.0.0/24"),
            ("${COMPOSE_SUBNET-fallback}", {}, "fallback"),
            ("${COMPOSE_SUBNET-fallback}", {"COMPOSE_SUBNET": ""}, ""),
            ("${COMPOSE_SUBNET}", {}, ""),
            ("${COMPOSE_SUBNET}", {"COMPOSE_SUBNET": "10.0.0.0/24"}, "10.0.0.0/24"),
            ("$WEB_EDGE_IP", {"WEB_EDGE_IP": "10.0.0.2"}, "10.0.0.2"),
            ("$WEB_EDGE_IP", {}, ""),
            (
                "${TRUSTED_PROXY_CIDRS:-${WEB_EDGE_IP:-172.28.0.2}/32}",
                {"WEB_EDGE_IP": "10.0.0.2"},
                "10.0.0.2/32",
            ),
            (
                "${TRUSTED_PROXY_CIDRS:-${WEB_EDGE_IP:-172.28.0.2}/32}",
                {"TRUSTED_PROXY_CIDRS": "10.8.0.10/32"},
                "10.8.0.10/32",
            ),
            ("$${LITERAL}", {}, "${LITERAL}"),
        ],
    )
    def test_expands_compose_interpolation_syntax(
        self, expression: str, values: dict[str, str], expected: str
    ) -> None:
        assert ComposeVariables(values).expand(expression) == expected

    @pytest.mark.parametrize(
        "expression",
        ["${UNCLOSED", "${}", "$", "${1INVALID:-x}"],
    )
    def test_rejects_malformed_interpolation(self, expression: str) -> None:
        with pytest.raises(TopologyError):
            ComposeVariables({}).expand(expression)

    def test_env_file_values_are_layered_and_process_environment_wins(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "# production\n"
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            'WEB_EDGE_IP="10.231.90.2" # static nginx address\n'
            "OTHER=ignored-by-compose\n",
            encoding="utf-8",
        )
        variables = ComposeVariables.from_sources(
            [env_file], {"WEB_EDGE_IP": "10.231.90.9"}
        )
        assert variables.expand("${COMPOSE_SUBNET:-172.28.0.0/24}") == "10.231.90.0/24"
        assert variables.expand("${WEB_EDGE_IP:-172.28.0.2}") == "10.231.90.9"

    def test_process_environment_alone_resolves_defaults(self) -> None:
        variables = ComposeVariables.from_sources(
            [], {"COMPOSE_SUBNET": "10.7.0.0/24", "WEB_EDGE_IP": "10.7.0.2"}
        )
        topology = ComposeTopologyParser(variables).parse(UPGRADED_COMPOSE)
        networks = {network.name: network for network in topology.networks}
        assert networks["edge"].subnets == ("10.7.0.0/24",)
        assert networks["edge"].ip_ranges == ("172.28.0.128/25",)
        web = next(service for service in topology.services if service.service == "web")
        assert web.memberships == (NetworkMembership("edge", "10.7.0.2"),)

    def test_missing_env_file_is_a_topology_error(self, tmp_path: Path) -> None:
        with pytest.raises(TopologyError):
            ComposeVariables.from_sources([tmp_path / "missing.env"], {})


class TestNetworkTopologyProjection:
    def test_projection_matches_pyyaml_for_repository_compose(self) -> None:
        text = COMPOSE.read_text(encoding="utf-8")
        compose = yaml.safe_load(text)
        variables = ComposeVariables({})
        topology = ComposeTopologyParser(variables).parse(text)

        networks = {network.name: network for network in topology.networks}
        assert set(networks) == set(compose["networks"])
        for name, definition in compose["networks"].items():
            raw = definition or {}
            assert networks[name].internal is bool(raw.get("internal", False))
            raw_subnets = [
                entry["subnet"] for entry in (raw.get("ipam") or {}).get("config", [])
            ]
            assert networks[name].subnets == tuple(
                variables.expand(subnet) for subnet in raw_subnets
            )
            raw_ranges = [
                entry["ip_range"]
                for entry in (raw.get("ipam") or {}).get("config", [])
                if entry.get("ip_range")
            ]
            assert networks[name].ip_ranges == tuple(
                variables.expand(ip_range) for ip_range in raw_ranges
            )

        services = {
            service.service: {member.network: member.ipv4_address for member in service.memberships}
            for service in topology.services
        }
        assert set(services) == set(compose["services"])
        for name, service in compose["services"].items():
            raw_networks = service.get("networks")
            if raw_networks is None:
                expected: dict[str, str | None] = {"default": None}
            elif isinstance(raw_networks, list):
                expected = {network: None for network in raw_networks}
            else:
                expected = {}
                for network, settings in raw_networks.items():
                    address = (settings or {}).get("ipv4_address")
                    expected[network] = variables.expand(address) if address else None
            assert services[name] == expected, name

        assert networks["edge"].subnets == ("172.28.0.0/24",)
        assert networks["edge"].ip_ranges == ("172.28.0.128/25",)
        assert networks["edge"].internal is False
        assert networks["internal"].internal is True
        assert services["web"] == {"edge": "172.28.0.2"}
        assert services["operations"] == {"internal": None}
        assert services["postgres"] == {"edge": None, "internal": None}

    def test_service_without_networks_attaches_to_default_network(self) -> None:
        text = (
            "services:\n"
            "  worker:\n"
            "    image: example/worker\n"
            "networks:\n"
            "  default: {}\n"
        )
        topology = ComposeTopologyParser(ComposeVariables({})).parse(text)
        assert topology.services[0].memberships == (NetworkMembership("default", None),)
        assert topology.networks[0].name == "default"
        assert topology.networks[0].subnets == ()

    def test_flow_and_block_network_syntax_project_identically(self) -> None:
        block = (
            "services:\n"
            "  web:\n"
            "    image: sextans-web\n"
            "    networks:\n"
            "      edge:\n"
            "        ipv4_address: 10.20.0.2\n"
            "networks:\n"
            "  edge:\n"
            "    ipam:\n"
            "      config:\n"
            "        - subnet: 10.20.0.0/24\n"
        )
        flow = (
            "services:\n"
            "  web:\n"
            "    image: sextans-web\n"
            "    networks: {edge: {ipv4_address: 10.20.0.2}}\n"
            "networks:\n"
            "  edge:\n"
            "    ipam:\n"
            "      config:\n"
            "        - subnet: 10.20.0.0/24\n"
        )
        parser = ComposeTopologyParser(ComposeVariables({}))
        assert parser.parse(block) == parser.parse(flow)

    def test_comments_blank_lines_and_order_do_not_change_topology(self) -> None:
        text = COMPOSE.read_text(encoding="utf-8")
        original_networks = (
            "networks:\n"
            "  edge:\n"
            "    ipam:\n"
            "      config:\n"
            "        - subnet: ${COMPOSE_SUBNET:-172.28.0.0/24}\n"
            "          ip_range: ${COMPOSE_IP_RANGE:-172.28.0.128/25}\n"
            "  internal:\n"
            "    internal: true\n"
        )
        reordered_networks = (
            "networks:\n"
            "  # the internal network has no IPAM configuration\n"
            "  internal:\n"
            "    internal: true\n"
            "\n"
            "  edge:\n"
            "    ipam:\n"
            "      config:\n"
            "        - subnet: ${COMPOSE_SUBNET:-172.28.0.0/24}  # pinned edge subnet\n"
            "          ip_range: ${COMPOSE_IP_RANGE:-172.28.0.128/25}  # dynamic half\n"
        )
        assert original_networks in text
        variant = "# a comment added before the document\n\n" + text.replace(
            original_networks, reordered_networks
        )
        parser = ComposeTopologyParser(ComposeVariables({}))
        topology = parser.parse(text)
        assert topology == parser.parse(variant)
        assert TopologyComparison(topology, topology).reasons() == ()

    @pytest.mark.parametrize(
        "text",
        [
            "services:\n  web:\n    image: sextans-web\n",
            "networks:\n  edge: {}\n",
            "this is not a compose mapping\n",
            "services:\n  - not-a-mapping\nnetworks:\n  edge: {}\n",
        ],
    )
    def test_malformed_compose_is_rejected(self, text: str) -> None:
        with pytest.raises(TopologyError):
            ComposeTopologyParser(ComposeVariables({})).parse(text)


class TestTopologyComparison:
    def test_legacy_to_edge_ipam_reports_network_and_static_address_changes(self) -> None:
        parser = ComposeTopologyParser(ComposeVariables({}))
        reasons = TopologyComparison(
            parser.parse(LEGACY_COMPOSE), parser.parse(UPGRADED_COMPOSE)
        ).reasons()
        joined = "\n".join(reasons)
        assert "network 'default' removed" in joined
        assert "network 'edge'" in joined and "172.28.0.0/24" in joined
        assert "network 'edge' ip_range added: 172.28.0.128/25" in joined
        assert "service 'web'" in joined and "172.28.0.2" in joined

    def test_resolved_env_values_are_used_in_comparison_reasons(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            "COMPOSE_IP_RANGE=10.231.90.128/25\n"
            "WEB_EDGE_IP=10.231.90.2\n",
            encoding="utf-8",
        )
        variables = ComposeVariables.from_sources([env_file], {})
        parser = ComposeTopologyParser(variables)
        reasons = TopologyComparison(
            parser.parse(LEGACY_COMPOSE), parser.parse(UPGRADED_COMPOSE)
        ).reasons()
        joined = "; ".join(reasons)
        assert "10.231.90.0/24" in joined
        assert "10.231.90.128/25" in joined
        assert "10.231.90.2" in joined
        assert "172.28.0.2" not in joined

    def test_ip_range_change_and_removal_are_reported(self) -> None:
        parser = ComposeTopologyParser(ComposeVariables({}))
        changed = UPGRADED_COMPOSE.replace(
            "ip_range: ${COMPOSE_IP_RANGE:-172.28.0.128/25}",
            "ip_range: ${COMPOSE_IP_RANGE:-172.28.0.0/25}",
        )
        reasons = TopologyComparison(
            parser.parse(UPGRADED_COMPOSE), parser.parse(changed)
        ).reasons()
        assert reasons == (
            "network 'edge' ip_range changed from 172.28.0.128/25 to 172.28.0.0/25",
        )
        reasons = TopologyComparison(
            parser.parse(UPGRADED_COMPOSE),
            parser.parse(STATIC_COMPOSE_WITHOUT_IP_RANGE),
        ).reasons()
        assert reasons == ("network 'edge' ip_range removed: 172.28.0.128/25",)
        assert TopologyComparison(
            parser.parse(changed), parser.parse(UPGRADED_COMPOSE)
        ).reasons() == (
            "network 'edge' ip_range changed from 172.28.0.0/25 to 172.28.0.128/25",
        )


class TestTopologyCommand:
    def test_compare_reports_changed_topology_with_exit_code_10(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        installed = tmp_path / "installed.yml"
        target = tmp_path / "target.yml"
        env_file = tmp_path / ".env"
        installed.write_text(LEGACY_COMPOSE, encoding="utf-8")
        target.write_text(UPGRADED_COMPOSE, encoding="utf-8")
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            "COMPOSE_IP_RANGE=10.231.90.128/25\n"
            "WEB_EDGE_IP=10.231.90.2\n",
            encoding="utf-8",
        )
        command = TopologyCommand(
            [
                "compare",
                "--installed",
                str(installed),
                "--target",
                str(target),
                "--env-file",
                str(env_file),
            ]
        )
        assert command.run() == 10
        output = capsys.readouterr().out
        assert output.startswith("network topology changed: ")
        assert "10.231.90.0/24" in output
        assert "10.231.90.128/25" in output
        assert "10.231.90.2" in output
        assert "172.28.0.2" not in output

    def test_compare_reports_unchanged_topology_with_exit_code_0(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        installed = tmp_path / "installed.yml"
        target = tmp_path / "target.yml"
        installed.write_text(UPGRADED_COMPOSE, encoding="utf-8")
        target.write_text(UPGRADED_COMPOSE + "\n# trailing comment\n", encoding="utf-8")
        command = TopologyCommand(
            ["compare", "--installed", str(installed), "--target", str(target)]
        )
        assert command.run() == 0
        output = capsys.readouterr().out
        assert "network topology changed" not in output
        assert "network topology unchanged" in output

    def test_compare_parse_failure_exits_with_code_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        broken = tmp_path / "broken.yml"
        broken.write_text("services:\n  web:\n    image: sextans-web\n", encoding="utf-8")
        command = TopologyCommand(
            ["compare", "--installed", str(broken), "--target", str(broken)]
        )
        assert command.run() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "network topology comparison failed" in captured.err

    def test_compare_missing_file_exits_with_code_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        valid = tmp_path / "valid.yml"
        valid.write_text(UPGRADED_COMPOSE, encoding="utf-8")
        command = TopologyCommand(
            [
                "compare",
                "--installed",
                str(tmp_path / "missing.yml"),
                "--target",
                str(valid),
            ]
        )
        assert command.run() == 2
        assert "network topology comparison failed" in capsys.readouterr().err

    def test_module_cli_runs_with_deploy_pythonpath(self, tmp_path: Path) -> None:
        installed = tmp_path / "installed.yml"
        target = tmp_path / "target.yml"
        installed.write_text(LEGACY_COMPOSE, encoding="utf-8")
        target.write_text(UPGRADED_COMPOSE, encoding="utf-8")
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT / "deploy"),
            "COMPOSE_SUBNET": "10.20.0.0/24",
            "COMPOSE_IP_RANGE": "10.20.0.128/25",
            "WEB_EDGE_IP": "10.20.0.2",
        }
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "upgrade.network_topology",
                "compare",
                "--installed",
                str(installed),
                "--target",
                str(target),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        assert result.returncode == 10, result.stderr
        assert "network topology changed:" in result.stdout
        assert "10.20.0.0/24" in result.stdout
        assert "10.20.0.2" in result.stdout

    def test_compare_requires_both_paths(self, capsys: pytest.CaptureFixture[str]) -> None:
        command = TopologyCommand(["compare", "--installed", "a.yml"])
        with pytest.raises(SystemExit) as exit_info:
            command.run()
        assert exit_info.value.code == 2
        captured = capsys.readouterr()
        assert "usage" in captured.err.lower()


class TestWebAddressReservation:
    def run_command(
        self, tmp_path: Path, compose_text: str, *env_args: str
    ) -> tuple[int, str, str]:
        compose = tmp_path / "docker-compose.yml"
        compose.write_text(compose_text, encoding="utf-8")
        command = TopologyCommand(
            ["web-address", "--compose", str(compose), *env_args]
        )
        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = command.run()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_reservation_uses_declared_default_ip_range(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)
        code, output, stderr = self.run_command(tmp_path, UPGRADED_COMPOSE)
        assert code == 0, stderr
        assert output == "edge 172.28.0.0/24 172.28.0.128/25 172.28.0.2\n"

    def test_reservation_uses_env_file_subnet_range_and_address(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            "COMPOSE_IP_RANGE=10.231.90.128/25\n"
            "WEB_EDGE_IP=10.231.90.2\n",
            encoding="utf-8",
        )
        code, output, stderr = self.run_command(
            tmp_path, UPGRADED_COMPOSE, "--env-file", str(env_file)
        )
        assert code == 0, stderr
        assert output == "edge 10.231.90.0/24 10.231.90.128/25 10.231.90.2\n"

    def test_reservation_honors_explicit_custom_ip_range(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            "COMPOSE_IP_RANGE=10.231.90.192/26\n"
            "WEB_EDGE_IP=10.231.90.2\n",
            encoding="utf-8",
        )
        code, output, stderr = self.run_command(
            tmp_path, UPGRADED_COMPOSE, "--env-file", str(env_file)
        )
        assert code == 0, stderr
        assert output == "edge 10.231.90.0/24 10.231.90.192/26 10.231.90.2\n"

    def test_reservation_computes_excluding_half_when_compose_has_no_ip_range(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.setenv("WEB_EDGE_IP", "10.231.90.250")
        env_file = tmp_path / ".env"
        env_file.write_text("COMPOSE_SUBNET=10.231.90.0/24\n", encoding="utf-8")
        code, output, stderr = self.run_command(
            tmp_path, STATIC_COMPOSE_WITHOUT_IP_RANGE, "--env-file", str(env_file)
        )
        assert code == 0, stderr
        assert output == "edge 10.231.90.0/24 10.231.90.0/25 10.231.90.250\n"

    def test_reservation_honors_requested_env_range_when_compose_has_no_ip_range(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.setenv("WEB_EDGE_IP", "10.231.90.250")
        monkeypatch.setenv("COMPOSE_IP_RANGE", "10.231.90.0/25")
        env_file = tmp_path / ".env"
        env_file.write_text("COMPOSE_SUBNET=10.231.90.0/24\n", encoding="utf-8")
        code, output, stderr = self.run_command(
            tmp_path, STATIC_COMPOSE_WITHOUT_IP_RANGE, "--env-file", str(env_file)
        )
        assert code == 0, stderr
        assert output == "edge 10.231.90.0/24 10.231.90.0/25 10.231.90.250\n"

    def test_reservation_rejects_ip_range_outside_subnet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            "COMPOSE_IP_RANGE=10.231.91.128/25\n"
            "WEB_EDGE_IP=10.231.90.2\n",
            encoding="utf-8",
        )
        code, output, stderr = self.run_command(
            tmp_path, UPGRADED_COMPOSE, "--env-file", str(env_file)
        )
        assert code == 2
        assert output == ""
        assert "COMPOSE_IP_RANGE=10.231.91.128/25" in stderr
        assert "outside COMPOSE_SUBNET=10.231.90.0/24" in stderr

    def test_reservation_rejects_ip_range_containing_web_address(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            "COMPOSE_IP_RANGE=10.231.90.0/25\n"
            "WEB_EDGE_IP=10.231.90.2\n",
            encoding="utf-8",
        )
        code, output, stderr = self.run_command(
            tmp_path, UPGRADED_COMPOSE, "--env-file", str(env_file)
        )
        assert code == 2
        assert output == ""
        assert "contains web address 10.231.90.2" in stderr

    def test_reservation_rejects_invalid_ip_range(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\n"
            "COMPOSE_IP_RANGE=10.231.90.1/25\n"
            "WEB_EDGE_IP=10.231.90.2\n",
            encoding="utf-8",
        )
        code, output, stderr = self.run_command(
            tmp_path, UPGRADED_COMPOSE, "--env-file", str(env_file)
        )
        assert code == 2
        assert output == ""
        assert "not a valid IPv4 CIDR network" in stderr

    def test_reservation_is_not_required_for_legacy_dynamic_web(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)
        code, output, stderr = self.run_command(tmp_path, LEGACY_COMPOSE)
        assert code == 4
        assert output == ""
        assert stderr == ""

    def test_reservation_rejects_address_outside_edge_subnet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.setenv("WEB_EDGE_IP", "10.231.91.2")
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.231.90.0/24\nCOMPOSE_IP_RANGE=10.231.90.128/25\n",
            encoding="utf-8",
        )
        code, output, stderr = self.run_command(
            tmp_path, UPGRADED_COMPOSE, "--env-file", str(env_file)
        )
        assert code == 2
        assert output == ""
        assert "web address reservation failed" in stderr


class TestNetworkIpamCheck:
    def run_check(
        self, ipam: str, subnet: str = "172.28.0.0/24", ip_range: str = "172.28.0.128/25"
    ) -> tuple[int, str, str]:
        command = TopologyCommand(
            [
                "check-network-ipam",
                "--network",
                "sextans_edge",
                "--ipam",
                ipam,
                "--subnet",
                subnet,
                "--ip-range",
                ip_range,
            ]
        )
        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = command.run()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_matching_subnet_and_ip_range_passes(self) -> None:
        code, output, stderr = self.run_check(
            '[{"Subnet":"172.28.0.0/24","IPRange":"172.28.0.128/25"}]'
        )
        assert code == 0, stderr
        assert output == ""
        assert stderr == ""

    def test_missing_ip_range_fails_with_remove_or_align_message(self) -> None:
        code, output, stderr = self.run_check('[{"Subnet":"172.28.0.0/24"}]')
        assert code == 2
        assert output == ""
        assert "found subnet=172.28.0.0/24 ip_range=none" in stderr
        assert "docker network rm sextans_edge" in stderr
        assert "align COMPOSE_SUBNET/COMPOSE_IP_RANGE" in stderr

    def test_different_ip_range_fails(self) -> None:
        code, output, stderr = self.run_check(
            '[{"Subnet":"172.28.0.0/24","IPRange":"172.28.0.0/25"}]'
        )
        assert code == 2
        assert "found subnet=172.28.0.0/24 ip_range=172.28.0.0/25" in stderr
        assert "COMPOSE_IP_RANGE=172.28.0.128/25" in stderr

    def test_invalid_ipam_json_fails(self) -> None:
        code, output, stderr = self.run_check("not-json")
        assert code == 2
        assert "network ipam check failed" in stderr

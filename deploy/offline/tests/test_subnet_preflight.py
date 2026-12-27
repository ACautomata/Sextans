from __future__ import annotations

import ipaddress
import json
import os
import subprocess
from pathlib import Path

import pytest
from offline.subnet_preflight import (
    DefaultNetworkInspector,
    DefaultRouteReader,
    DeployEnvironment,
    DockerNetworkRecord,
    DockerProbeOutcome,
    HostRouteOutcome,
    HostRouteTable,
    PreflightCommand,
    SubnetPreflight,
)

ROOT = Path(__file__).resolve().parents[3]
INSTALL_SCRIPT = ROOT / "deploy/offline/install.sh"


class StubDockerInspector:
    def __init__(self, outcome: DockerProbeOutcome) -> None:
        self._outcome = outcome

    def collect(self) -> DockerProbeOutcome:
        return self._outcome


class StubRouteReader:
    def __init__(self, outcome: HostRouteOutcome) -> None:
        self._outcome = outcome

    def collect(self) -> HostRouteOutcome:
        return self._outcome


class TestDeployEnvironment:
    def test_process_environment_overrides_dotenv_files(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=10.20.0.0/24\nWEB_EDGE_IP=10.20.0.2\n", encoding="utf-8"
        )
        override = tmp_path / "override.env"
        override.write_text("WEB_EDGE_IP=10.20.0.3\n", encoding="utf-8")
        environment = DeployEnvironment.resolve(
            [env_file, override],
            {"COMPOSE_SUBNET": "10.30.0.0/24"},
        )
        assert environment.lookup("COMPOSE_SUBNET", "172.28.0.0/24") == (
            "10.30.0.0/24",
            "environment",
        )
        assert environment.lookup("WEB_EDGE_IP", "172.28.0.2") == ("10.20.0.3", str(override))

    def test_ignores_comments_blank_lines_and_quotes(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "# COMPOSE_SUBNET=172.28.0.0/24\n\n"
            "COMPOSE_SUBNET='10.40.0.0/24' # edge\n"
            'WEB_EDGE_IP="10.40.0.2"\n',
            encoding="utf-8",
        )
        environment = DeployEnvironment.resolve([env_file], {})
        assert environment.lookup("COMPOSE_SUBNET", "172.28.0.0/24")[0] == "10.40.0.0/24"
        assert environment.lookup("WEB_EDGE_IP", "172.28.0.2")[0] == "10.40.0.2"
        assert environment.lookup("MISSING", "fallback") == ("fallback", "default")


class TestSubnetPreflight:
    def build_preflight(
        self,
        tmp_path: Path,
        dotenv: str,
        inspector: StubDockerInspector,
        routes: StubRouteReader,
        ignore_project_networks: bool = False,
    ) -> SubnetPreflight:
        env_file = tmp_path / ".env"
        env_file.write_text(dotenv, encoding="utf-8")
        environment = DeployEnvironment.resolve([env_file], {})
        return SubnetPreflight(
            environment,
            inspector,
            routes,
            "sextans",
            env_file,
            ignore_project_networks=ignore_project_networks,
        )

    def test_valid_free_subnet_passes(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=10.50.0.0/24\nCOMPOSE_IP_RANGE=10.50.0.128/25\nWEB_EDGE_IP=10.50.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "bridge",
                            (ipaddress.ip_network("172.17.0.0/16"),),
                            None,
                            None,
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(
                HostRouteOutcome((ipaddress.ip_network("172.17.0.0/16"),), ())
            ),
        )
        report = preflight.evaluate()
        assert report.passed is True
        assert report.failures == ()
        assert "10.50.0.0/24" in report.summary
        assert "COMPOSE_IP_RANGE=10.50.0.128/25" in report.summary

    @pytest.mark.parametrize(
        "range_value",
        ["not-a-cidr", "10.50.0.128", "10.50.0.128/33", "fd00::/64", "10.50.0.129/25"],
    )
    def test_invalid_compose_ip_range_fails_with_env_file_remedy(
        self, tmp_path: Path, range_value: str
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=10.50.0.0/24\n"
            f"COMPOSE_IP_RANGE={range_value}\n"
            "WEB_EDGE_IP=10.50.0.2\n",
            StubDockerInspector(DockerProbeOutcome((), (), ())),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "COMPOSE_IP_RANGE" in joined
        assert str(tmp_path / ".env") in joined
        assert "COMPOSE_IP_RANGE=10.50.0.128/25" in joined

    def test_custom_subnet_without_explicit_range_fails_with_exact_remedy(
        self, tmp_path: Path
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=10.50.0.0/24\nWEB_EDGE_IP=10.50.0.2\n",
            StubDockerInspector(DockerProbeOutcome((), (), ())),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "COMPOSE_IP_RANGE=172.28.0.128/25" in joined
        assert "outside COMPOSE_SUBNET=10.50.0.0/24" in joined
        assert "COMPOSE_IP_RANGE=10.50.0.128/25" in joined
        assert str(tmp_path / ".env") in joined

    def test_ip_range_outside_subnet_fails_with_remedy(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=10.50.0.0/24\n"
            "COMPOSE_IP_RANGE=10.51.0.128/25\n"
            "WEB_EDGE_IP=10.50.0.2\n",
            StubDockerInspector(DockerProbeOutcome((), (), ())),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "COMPOSE_IP_RANGE=10.51.0.128/25" in joined
        assert "outside COMPOSE_SUBNET=10.50.0.0/24" in joined
        assert "COMPOSE_IP_RANGE=10.50.0.128/25" in joined

    def test_ip_range_containing_web_edge_ip_fails_with_remedy(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=10.50.0.0/24\n"
            "COMPOSE_IP_RANGE=10.50.0.0/25\n"
            "WEB_EDGE_IP=10.50.0.2\n",
            StubDockerInspector(DockerProbeOutcome((), (), ())),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "WEB_EDGE_IP=10.50.0.2" in joined
        assert "inside COMPOSE_IP_RANGE=10.50.0.0/25" in joined
        assert "COMPOSE_IP_RANGE=10.50.0.128/25" in joined

    def test_existing_project_edge_without_ip_range_fails(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "sextans_edge",
                            (ipaddress.ip_network("172.28.0.0/24"),),
                            "sextans",
                            "edge",
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "ip_range none" in joined
        assert "COMPOSE_IP_RANGE=172.28.0.128/25" in joined
        assert "docker network rm sextans_edge" in joined

    def test_existing_project_edge_with_different_ip_range_fails(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "sextans_edge",
                            (ipaddress.ip_network("172.28.0.0/24"),),
                            "sextans",
                            "edge",
                            ip_ranges=(ipaddress.ip_network("172.28.0.0/25"),),
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "172.28.0.0/25" in joined
        assert "COMPOSE_IP_RANGE=172.28.0.128/25" in joined
        assert "docker network rm sextans_edge" in joined

    @pytest.mark.parametrize(
        "subnet",
        ["not-a-cidr", "10.50.0.0", "10.50.0.0/33", "fd00::/64", "10.50.0.1/24"],
    )
    def test_invalid_cidr_fails_with_env_file_remedy(self, tmp_path: Path, subnet: str) -> None:
        preflight = self.build_preflight(
            tmp_path,
            f"COMPOSE_SUBNET={subnet}\nWEB_EDGE_IP=10.50.0.2\n",
            StubDockerInspector(DockerProbeOutcome((), (), ())),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "COMPOSE_SUBNET" in joined
        assert str(tmp_path / ".env") in joined
        assert "10.50.0.0/24" in joined

    def test_edge_ip_outside_subnet_fails(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=10.50.0.0/24\nCOMPOSE_IP_RANGE=10.50.0.128/25\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(DockerProbeOutcome((), (), ())),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "WEB_EDGE_IP=172.28.0.2" in joined
        assert "10.50.0.0/24" in joined
        assert str(tmp_path / ".env") in joined

    def test_overlap_with_existing_docker_network_fails_with_fix(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "corp-vpn",
                            (ipaddress.ip_network("172.28.0.0/16"),),
                            None,
                            None,
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "corp-vpn" in joined
        assert "172.28.0.0/16" in joined
        assert "COMPOSE_SUBNET=" in joined and "WEB_EDGE_IP=" in joined
        assert str(tmp_path / ".env") in joined
        assert "10.50.0.0/24" in joined and "10.50.0.2" in joined

    def test_reuses_matching_compose_project_edge_network(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "sextans_edge",
                            (ipaddress.ip_network("172.28.0.0/24"),),
                            "sextans",
                            "edge",
                            ip_ranges=(ipaddress.ip_network("172.28.0.128/25"),),
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(
                HostRouteOutcome((ipaddress.ip_network("172.28.0.0/24"),), ())
            ),
        )
        report = preflight.evaluate()
        assert report.passed is True, report.failures

    def test_existing_project_edge_with_different_subnet_fails(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "sextans_edge",
                            (ipaddress.ip_network("172.29.0.0/24"),),
                            "sextans",
                            "edge",
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "sextans_edge" in joined
        assert "docker network rm sextans_edge" in joined
        assert "172.29.0.0/24" in joined

    def test_overlap_with_daemon_address_pool_is_a_notice(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(),
                    address_pools=(ipaddress.ip_network("172.16.0.0/12"),),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is True
        assert report.failures == ()
        joined = "\n".join(report.notices)
        assert "address pool" in joined
        assert "172.16.0.0/12" in joined
        assert "COMPOSE_SUBNET=" in joined

    def test_default_compose_subnet_passes_with_stock_docker_address_pools(
        self, tmp_path: Path
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(),
                    address_pools=(
                        ipaddress.ip_network("172.16.0.0/12"),
                        ipaddress.ip_network("192.168.0.0/16"),
                    ),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is True
        assert report.failures == ()
        assert any("address pool" in notice for notice in report.notices)

    def test_overlap_with_host_route_fails_with_fix(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(DockerProbeOutcome((), (), ())),
            StubRouteReader(
                HostRouteOutcome((ipaddress.ip_network("172.28.0.0/24"),), ())
            ),
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "host route" in joined
        assert "172.28.0.0/24" in joined
        assert "COMPOSE_SUBNET=" in joined and "WEB_EDGE_IP=" in joined

    def test_host_route_equal_to_existing_docker_network_is_not_reported_twice(
        self, tmp_path: Path
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=10.50.0.0/24\nCOMPOSE_IP_RANGE=10.50.0.128/25\nWEB_EDGE_IP=10.50.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "bridge",
                            (ipaddress.ip_network("172.17.0.0/16"),),
                            None,
                            None,
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(
                HostRouteOutcome((ipaddress.ip_network("172.17.0.0/16"),), ())
            ),
        )
        report = preflight.evaluate()
        assert report.passed is True
        assert report.failures == ()

    def test_unavailable_docker_probe_is_reported_as_notice_not_failure(
        self, tmp_path: Path
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(),
                    address_pools=(),
                    notices=(
                        "docker daemon is not reachable: Cannot connect to the Docker daemon",
                    ),
                )
            ),
            StubRouteReader(
                HostRouteOutcome((), ("host routing table is unavailable: no ip or netstat",))
            ),
        )
        report = preflight.evaluate()
        assert report.passed is True
        assert report.failures == ()
        assert any("docker daemon" in notice for notice in report.notices)
        assert any("host routing table" in notice for notice in report.notices)


    def test_project_networks_conflict_without_ignore_flag(self, tmp_path: Path) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "sextans_default",
                            (ipaddress.ip_network("172.28.0.0/24"),),
                            None,
                            None,
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
        )
        report = preflight.evaluate()
        assert report.passed is False
        assert "sextans_default" in "\n".join(report.failures)

    def test_ignore_project_networks_skips_project_default_and_edge_networks(
        self, tmp_path: Path
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "sextans_default",
                            (ipaddress.ip_network("172.28.0.0/24"),),
                            None,
                            None,
                        ),
                        DockerNetworkRecord(
                            "sextans_edge",
                            (ipaddress.ip_network("172.28.0.0/24"),),
                            "sextans",
                            "edge",
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((ipaddress.ip_network("172.28.0.0/24"),), ())),
            ignore_project_networks=True,
        )
        report = preflight.evaluate()
        assert report.passed is True, report.failures
        assert report.failures == ()

    def test_ignore_project_networks_still_reports_other_docker_networks(
        self, tmp_path: Path
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(
                        DockerNetworkRecord(
                            "sextans_default",
                            (ipaddress.ip_network("172.28.0.0/24"),),
                            "sextans",
                            "default",
                        ),
                        DockerNetworkRecord(
                            "other_edge",
                            (ipaddress.ip_network("172.28.0.0/16"),),
                            "other",
                            "edge",
                        ),
                    ),
                    address_pools=(),
                    notices=(),
                )
            ),
            StubRouteReader(HostRouteOutcome((), ())),
            ignore_project_networks=True,
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "other_edge" in joined
        assert "sextans_default" not in joined

    def test_ignore_project_networks_keeps_address_pool_notice_and_host_route_check(
        self, tmp_path: Path
    ) -> None:
        preflight = self.build_preflight(
            tmp_path,
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            StubDockerInspector(
                DockerProbeOutcome(
                    networks=(),
                    address_pools=(ipaddress.ip_network("172.16.0.0/12"),),
                    notices=(),
                )
            ),
            StubRouteReader(
                HostRouteOutcome((ipaddress.ip_network("172.28.0.0/24"),), ())
            ),
            ignore_project_networks=True,
        )
        report = preflight.evaluate()
        assert report.passed is False
        joined = "\n".join(report.failures)
        assert "address pool" not in joined
        assert "host route" in joined
        assert any("address pool" in notice for notice in report.notices)


class TestPreflightCommandIgnoreProjectNetworks:
    def test_cli_flag_ignores_only_project_networks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n", encoding="utf-8"
        )
        outcome = DockerProbeOutcome(
            networks=(
                DockerNetworkRecord(
                    "sextans_default",
                    (ipaddress.ip_network("172.28.0.0/24"),),
                    "sextans",
                    "default",
                ),
            ),
            address_pools=(),
            notices=(),
        )
        monkeypatch.setattr(
            "offline.subnet_preflight.DefaultNetworkInspector",
            lambda: StubDockerInspector(outcome),
        )
        monkeypatch.setattr(
            "offline.subnet_preflight.DefaultRouteReader",
            lambda: StubRouteReader(HostRouteOutcome((), ())),
        )
        monkeypatch.setenv("COMPOSE_PROJECT_NAME", "sextans")
        monkeypatch.delenv("COMPOSE_SUBNET", raising=False)
        monkeypatch.delenv("COMPOSE_IP_RANGE", raising=False)
        monkeypatch.delenv("WEB_EDGE_IP", raising=False)

        refused = PreflightCommand(["--install-dir", str(tmp_path)])
        assert refused.run() == 1
        assert "sextans_default" in capsys.readouterr().err

        allowed = PreflightCommand(
            ["--install-dir", str(tmp_path), "--ignore-project-networks"]
        )
        assert allowed.run() == 0
        assert "is available" in capsys.readouterr().out


class TestDeployEnvironmentProbeImplementations:
    def test_host_route_table_parses_linux_ip_route_output(self) -> None:
        table = HostRouteTable.from_ip_route_output(
            "default via 192.168.1.1 dev eth0\n"
            "172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1\n"
            "172.28.0.0 dev br-edge scope link\n"
            "10.0.0.0/8 via 192.168.1.1 dev eth0\n"
        )
        assert ipaddress.ip_network("172.17.0.0/16") in table.networks
        assert ipaddress.ip_network("172.28.0.0/32") in table.networks
        assert ipaddress.ip_network("10.0.0.0/8") in table.networks

    def test_host_route_table_parses_macos_netstat_output(self) -> None:
        table = HostRouteTable.from_netstat_output(
            "Routing tables\n\nInternet:\n"
            "Destination        Gateway            Flags               Netif Expire\n"
            "default            172.18.128.1       UGScg                 en0\n"
            "1                  198.18.0.1         UGSc             utun1024\n"
            "127                127.0.0.1          UCS                   lo0\n"
            "172.18.128/17      link#14            UCS                   en0\n"
            "172.28.0.0/24      192.168.1.1        UGSc                  en0\n"
            "255.255.255.255/32 link#14            UCS                   en0\n"
        )
        assert ipaddress.ip_network("127.0.0.0/8") in table.networks
        assert ipaddress.ip_network("172.18.128.0/17") in table.networks
        assert ipaddress.ip_network("172.28.0.0/24") in table.networks
        assert ipaddress.ip_network("172.18.128.1/32") not in table.networks

    def test_default_network_inspector_reports_unavailable_docker_as_notice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                ["docker", "network", "ls"],
                1,
                "",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
            )

        monkeypatch.setattr(
            "offline.subnet_preflight.subprocess.run",
            fake_run,
        )
        outcome = DefaultNetworkInspector().collect()
        assert outcome.networks == ()
        assert any("Docker daemon" in notice for notice in outcome.notices)

    def test_default_route_reader_reports_unavailable_commands(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def missing_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(["ip"], 127, "", "ip: command not found")

        monkeypatch.setattr(
            "offline.subnet_preflight.subprocess.run",
            missing_run,
        )
        outcome = DefaultRouteReader().collect()
        assert outcome.routes == ()
        assert any("host routing table" in notice for notice in outcome.notices)


    def test_default_network_inspector_parses_ip_range(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = iter(
            [
                subprocess.CompletedProcess(
                    ["docker", "network", "ls"], 0, "sextans_edge\n", ""
                ),
                subprocess.CompletedProcess(
                    ["docker", "network", "inspect", "sextans_edge"],
                    0,
                    json.dumps(
                        [
                            {
                                "Name": "sextans_edge",
                                "IPAM": {
                                    "Config": [
                                        {
                                            "Subnet": "172.28.0.0/24",
                                            "IPRange": "172.28.0.128/25",
                                        }
                                    ]
                                },
                                "Labels": {
                                    "com.docker.compose.project": "sextans",
                                    "com.docker.compose.network": "edge",
                                },
                            }
                        ]
                    ),
                    "",
                ),
                subprocess.CompletedProcess(
                    ["docker", "info"], 0, json.dumps({"DefaultAddressPools": []}), ""
                ),
            ]
        )

        def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            return next(calls)

        monkeypatch.setattr("offline.subnet_preflight.subprocess.run", fake_run)
        outcome = DefaultNetworkInspector().collect()
        assert outcome.networks == (
            DockerNetworkRecord(
                "sextans_edge",
                (ipaddress.ip_network("172.28.0.0/24"),),
                "sextans",
                "edge",
                ip_ranges=(ipaddress.ip_network("172.28.0.128/25"),),
            ),
        )


class TestInstallScriptSubnetPreflight:
    def run_installer(
        self,
        tmp_path: Path,
        *,
        dotenv: str,
        docker_networks: str = "bridge\n",
        docker_inspect: str | None = None,
        docker_info: str | None = None,
        docker_exit: int = 0,
        host_routes: str = "",
        netstat_routes: str = "",
    ) -> subprocess.CompletedProcess[str]:
        package = tmp_path / "sextans-offline-0.1.0"
        package.mkdir(exist_ok=True)
        env_tag = package.name
        stub_bin = tmp_path / f"bin-{env_tag}"
        stub_bin.mkdir(exist_ok=True)
        fixtures = tmp_path / f"fixtures-{env_tag}"
        fixtures.mkdir(exist_ok=True)
        inspect_payload = docker_inspect or json.dumps([])
        info_payload = docker_info or "{}"
        (fixtures / "networks").write_text(docker_networks, encoding="utf-8")
        (fixtures / "inspect").write_text(inspect_payload, encoding="utf-8")
        (fixtures / "info").write_text(info_payload, encoding="utf-8")
        (fixtures / "routes").write_text(host_routes, encoding="utf-8")
        (fixtures / "netstat").write_text(netstat_routes, encoding="utf-8")
        docker = stub_bin / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            f"if [ \"$2\" = 'ls' ]; then cat '{fixtures / 'networks'}'; "
            f"exit {docker_exit}; fi\n"
            f"if [ \"$2\" = 'inspect' ]; then cat '{fixtures / 'inspect'}'; exit 0; fi\n"
            f"if [ \"$1\" = 'info' ]; then cat '{fixtures / 'info'}'; exit 0; fi\n"
            "echo \"unexpected docker call: $*\" >&2\n"
            "exit 99\n",
            encoding="utf-8",
        )
        docker.chmod(0o755)
        ip_command = stub_bin / "ip"
        ip_command.write_text(
            f"#!/usr/bin/env bash\ncat '{fixtures / 'routes'}'\n",
            encoding="utf-8",
        )
        ip_command.chmod(0o755)
        netstat = stub_bin / "netstat"
        netstat.write_text(
            f"#!/usr/bin/env bash\ncat '{fixtures / 'netstat'}'\n",
            encoding="utf-8",
        )
        netstat.chmod(0o755)
        override = tmp_path / f"override-{env_tag}.env"
        override.write_text(dotenv, encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{stub_bin}:{os.environ['PATH']}",
            "COMPOSE_PROJECT_NAME": "sextans",
        }
        env.pop("COMPOSE_SUBNET", None)
        env.pop("COMPOSE_IP_RANGE", None)
        env.pop("WEB_EDGE_IP", None)
        return subprocess.run(
            [
                "bash",
                str(INSTALL_SCRIPT),
                "--dry-run",
                "--package",
                str(package),
                "--env-file",
                str(override),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def test_dry_run_passes_for_free_subnet_without_docker_writes(self, tmp_path: Path) -> None:
        result = self.run_installer(
            tmp_path,
            dotenv="COMPOSE_SUBNET=10.50.0.0/24\nCOMPOSE_IP_RANGE=10.50.0.128/25\nWEB_EDGE_IP=10.50.0.2\n",
            docker_inspect=json.dumps(
                [
                    {
                        "Name": "bridge",
                        "IPAM": {"Config": [{"Subnet": "172.17.0.0/16"}]},
                        "Labels": None,
                    }
                ]
            ),
            docker_info=json.dumps({"DefaultAddressPools": []}),
            host_routes="default via 192.168.1.1 dev eth0\n172.17.0.0/16 dev docker0\n",
        )
        assert result.returncode == 0, result.stderr
        assert "10.50.0.0/24" in result.stdout
        assert "[dry-run]" in result.stdout

    def test_dry_run_fails_before_compose_when_docker_network_conflicts(
        self, tmp_path: Path
    ) -> None:
        result = self.run_installer(
            tmp_path,
            dotenv="COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            docker_networks="bridge\ncorp-vpn\n",
            docker_inspect=json.dumps(
                [
                    {
                        "Name": "corp-vpn",
                        "IPAM": {"Config": [{"Subnet": "172.28.0.0/16"}]},
                        "Labels": None,
                    }
                ]
            ),
            docker_info=json.dumps({"DefaultAddressPools": []}),
            host_routes="",
        )
        assert result.returncode != 0
        assert "corp-vpn" in result.stderr
        assert "COMPOSE_SUBNET" in result.stderr
        assert "WEB_EDGE_IP" in result.stderr
        assert "compose" not in result.stdout or "up -d" not in result.stdout

    def test_dry_run_fails_for_host_route_conflict(self, tmp_path: Path) -> None:
        result = self.run_installer(
            tmp_path,
            dotenv="COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            docker_inspect=json.dumps([]),
            docker_info=json.dumps({"DefaultAddressPools": []}),
            host_routes="172.28.0.0/24 dev br0 scope link\n",
        )
        assert result.returncode != 0
        assert "host route" in result.stderr
        assert "172.28.0.0/24" in result.stderr

    def test_dry_run_fails_for_invalid_cidr(self, tmp_path: Path) -> None:
        result = self.run_installer(
            tmp_path,
            dotenv="COMPOSE_SUBNET=not-a-cidr\nWEB_EDGE_IP=10.50.0.2\n",
        )
        assert result.returncode != 0
        assert "COMPOSE_SUBNET" in result.stderr
        assert ".env" in result.stderr

    def test_dry_run_warns_without_failing_when_docker_is_unavailable(
        self, tmp_path: Path
    ) -> None:
        result = self.run_installer(
            tmp_path,
            dotenv="COMPOSE_SUBNET=172.28.0.0/24\nWEB_EDGE_IP=172.28.0.2\n",
            docker_exit=1,
            host_routes="",
            netstat_routes="Internet:\nDestination Gateway Flags Netif\n",
        )
        assert result.returncode == 0, result.stderr
        assert "notice" in result.stderr.lower()
        assert "Docker" in result.stderr

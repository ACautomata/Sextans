"""Read-only preflight for the Compose edge network subnet and dynamic range.

The bundled reverse proxy and the Compose edge network require a dedicated
``COMPOSE_SUBNET`` with a dynamic ``COMPOSE_IP_RANGE`` inside it that excludes
the static ``WEB_EDGE_IP``. Before installation starts any container the
preflight validates those settings against the deployment ``.env`` and probes
the host read-only (Docker networks, Docker daemon address pools and the host
routing table). Overlap with broad daemon default address pools is reported as
a notice because explicit Compose subnets remain usable, while conflicts with
existing Docker networks or host routes fail closed. When a probe cannot run
reliably the preflight reports an explicit notice instead of guessing or failing
on a false positive.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

DEFAULT_COMPOSE_SUBNET = "172.28.0.0/24"
DEFAULT_COMPOSE_IP_RANGE = "172.28.0.128/25"
DEFAULT_WEB_EDGE_IP = "172.28.0.2"
DEFAULT_PROJECT_NAME = "sextans"
DEFAULT_SUGGESTED_SUBNET = "10.50.0.0/24"
# Catch-all VPN split-default routes (/0-/7) cover every subnet and are overridden
# by Docker's more specific bridge route; only report concrete overlapping routes.
MIN_CONFLICTING_ROUTE_PREFIX = 8

_DOTENV_ASSIGNMENT = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_NETSTAT_DESTINATION = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:/[0-9]+)?$")


class PreflightViolation(Exception):
    """A deployment setting or probed network conflict blocks installation."""


class DotenvFile:
    """KEY=VALUE entries parsed from one dotenv file."""

    def __init__(self, path: Path, values: Mapping[str, str]) -> None:
        self._path = path
        self._values = dict(values)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def values(self) -> Mapping[str, str]:
        return dict(self._values)

    @classmethod
    def read(cls, path: Path) -> DotenvFile:
        return cls.parse(path, path.read_text(encoding="utf-8"))

    @classmethod
    def parse(cls, path: Path, text: str) -> DotenvFile:
        values: dict[str, str] = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = _DOTENV_ASSIGNMENT.match(line)
            if not match:
                continue
            values[match.group(1)] = cls._clean_value(match.group(2))
        return cls(path, values)

    @staticmethod
    def _clean_value(raw: str) -> str:
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            return value[1:-1]
        if value[:1] in {"'", '"'}:
            quote = value[0]
            closing = value.find(quote, 1)
            if closing > 0:
                return value[1:closing]
        if " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        return value


class DeployEnvironment:
    """Resolves deployment variables from layered dotenv files and the process env."""

    def __init__(self, values: Mapping[str, str], origins: Mapping[str, str]) -> None:
        self._values = dict(values)
        self._origins = dict(origins)

    @classmethod
    def resolve(
        cls,
        env_files: Sequence[Path],
        process_environment: Mapping[str, str],
    ) -> DeployEnvironment:
        values: dict[str, str] = {}
        origins: dict[str, str] = {}
        for path in env_files:
            if not Path(path).is_file():
                continue
            dotenv = DotenvFile.read(Path(path))
            for name, value in dotenv.values.items():
                values[name] = value
                origins[name] = str(dotenv.path)
        for name, value in process_environment.items():
            if value == "":
                continue
            values[name] = value
            origins[name] = "environment"
        return cls(values, origins)

    def lookup(self, name: str, default: str) -> tuple[str, str]:
        if name not in self._values or self._values[name] == "":
            return default, "default"
        return self._values[name], self._origins[name]


class SubnetConfiguration:
    """Validated COMPOSE_SUBNET, COMPOSE_IP_RANGE and WEB_EDGE_IP configuration."""

    def __init__(
        self,
        subnet: ipaddress.IPv4Network,
        ip_range: ipaddress.IPv4Network,
        edge_ip: ipaddress.IPv4Address,
        subnet_origin: str,
        ip_range_origin: str,
        edge_ip_origin: str,
    ) -> None:
        self._subnet = subnet
        self._ip_range = ip_range
        self._edge_ip = edge_ip
        self._subnet_origin = subnet_origin
        self._ip_range_origin = ip_range_origin
        self._edge_ip_origin = edge_ip_origin

    @property
    def subnet(self) -> ipaddress.IPv4Network:
        return self._subnet

    @property
    def ip_range(self) -> ipaddress.IPv4Network:
        return self._ip_range

    @property
    def edge_ip(self) -> ipaddress.IPv4Address:
        return self._edge_ip

    @classmethod
    def resolve(cls, environment: DeployEnvironment, remedy_file: Path) -> SubnetConfiguration:
        raw_subnet, subnet_origin = environment.lookup("COMPOSE_SUBNET", DEFAULT_COMPOSE_SUBNET)
        raw_range, range_origin = environment.lookup(
            "COMPOSE_IP_RANGE", DEFAULT_COMPOSE_IP_RANGE
        )
        raw_edge_ip, edge_ip_origin = environment.lookup("WEB_EDGE_IP", DEFAULT_WEB_EDGE_IP)
        suggestion = FreeSubnetFinder(()).find()
        subnet = cls._parse_subnet(raw_subnet, subnet_origin, remedy_file, suggestion)
        edge_ip = cls._parse_edge_ip(raw_edge_ip, edge_ip_origin, subnet, remedy_file, suggestion)
        ip_range = cls._parse_ip_range(
            raw_range,
            range_origin,
            subnet,
            edge_ip,
            edge_ip_origin,
            remedy_file,
        )
        return cls(
            subnet,
            ip_range,
            edge_ip,
            subnet_origin,
            range_origin,
            edge_ip_origin,
        )

    @classmethod
    def recommended_range(
        cls, subnet: ipaddress.IPv4Network, edge_ip: ipaddress.IPv4Address
    ) -> ipaddress.IPv4Network:
        try:
            halves = list(subnet.subnets(new_prefix=subnet.prefixlen + 1))
        except ValueError:
            return ipaddress.ip_network(DEFAULT_COMPOSE_IP_RANGE)
        for half in halves:
            if edge_ip not in half:
                return half
        return ipaddress.ip_network(DEFAULT_COMPOSE_IP_RANGE)

    @classmethod
    def _parse_subnet(
        cls,
        raw_subnet: str,
        origin: str,
        remedy_file: Path,
        suggestion: tuple[ipaddress.IPv4Network, ipaddress.IPv4Address],
    ) -> ipaddress.IPv4Network:
        example_subnet, example_edge_ip = suggestion
        example_range = cls.recommended_range(example_subnet, example_edge_ip)
        try:
            if "/" not in raw_subnet:
                raise ValueError("missing prefix length")
            parsed = ipaddress.ip_network(raw_subnet, strict=True)
            if not isinstance(parsed, ipaddress.IPv4Network):
                raise ValueError("IPv6 subnets are not supported by the Compose IPv4 IPAM")
        except ValueError as error:
            raise PreflightViolation(
                f"COMPOSE_SUBNET={raw_subnet} (from {origin}) is not a valid IPv4 CIDR network "
                f"({error}); set COMPOSE_SUBNET={example_subnet}, "
                f"COMPOSE_IP_RANGE={example_range} and WEB_EDGE_IP={example_edge_ip} in "
                f"{remedy_file}, then rerun install."
            ) from error
        return parsed

    @classmethod
    def _parse_edge_ip(
        cls,
        raw_edge_ip: str,
        origin: str,
        subnet: ipaddress.IPv4Network,
        remedy_file: Path,
        suggestion: tuple[ipaddress.IPv4Network, ipaddress.IPv4Address],
    ) -> ipaddress.IPv4Address:
        example_subnet, example_edge_ip = suggestion
        example_inside = (
            example_edge_ip if example_subnet == subnet else subnet.network_address + 2
        )
        example_range = cls.recommended_range(subnet, example_inside)
        try:
            parsed = ipaddress.ip_address(raw_edge_ip)
            if not isinstance(parsed, ipaddress.IPv4Address):
                raise ValueError("IPv6 addresses are not supported by the Compose IPv4 IPAM")
        except ValueError as error:
            raise PreflightViolation(
                f"WEB_EDGE_IP={raw_edge_ip} (from {origin}) is not a valid IPv4 address "
                f"({error}); set WEB_EDGE_IP={example_inside} inside COMPOSE_SUBNET={subnet} "
                f"and COMPOSE_IP_RANGE={example_range} in {remedy_file}, then rerun install."
            ) from error
        if parsed not in subnet:
            raise PreflightViolation(
                f"WEB_EDGE_IP={raw_edge_ip} (from {origin}) is outside "
                f"COMPOSE_SUBNET={subnet}; set WEB_EDGE_IP={example_inside} inside "
                f"COMPOSE_SUBNET={subnet} and COMPOSE_IP_RANGE={example_range} in "
                f"{remedy_file}, then rerun install."
            )
        if parsed in (subnet.network_address, subnet.broadcast_address):
            raise PreflightViolation(
                f"WEB_EDGE_IP={raw_edge_ip} (from {origin}) is the network or broadcast address "
                f"of COMPOSE_SUBNET={subnet}; set WEB_EDGE_IP={example_inside} in "
                f"{remedy_file}, then rerun install."
            )
        return parsed

    @classmethod
    def _parse_ip_range(
        cls,
        raw_range: str,
        origin: str,
        subnet: ipaddress.IPv4Network,
        edge_ip: ipaddress.IPv4Address,
        edge_ip_origin: str,
        remedy_file: Path,
    ) -> ipaddress.IPv4Network:
        example_range = cls.recommended_range(subnet, edge_ip)
        try:
            if "/" not in raw_range:
                raise ValueError("missing prefix length")
            parsed = ipaddress.ip_network(raw_range, strict=True)
            if not isinstance(parsed, ipaddress.IPv4Network):
                raise ValueError("IPv6 ranges are not supported by the Compose IPv4 IPAM")
        except ValueError as error:
            raise PreflightViolation(
                f"COMPOSE_IP_RANGE={raw_range} (from {origin}) is not a valid IPv4 CIDR "
                f"network ({error}); set COMPOSE_IP_RANGE={example_range} (inside "
                f"COMPOSE_SUBNET={subnet} and excluding WEB_EDGE_IP={edge_ip}) in "
                f"{remedy_file}, then rerun install."
            ) from error
        if not parsed.subnet_of(subnet):
            raise PreflightViolation(
                f"COMPOSE_IP_RANGE={raw_range} (from {origin}) is outside "
                f"COMPOSE_SUBNET={subnet}; set COMPOSE_IP_RANGE={example_range} (inside "
                f"COMPOSE_SUBNET={subnet} and excluding WEB_EDGE_IP={edge_ip}) in "
                f"{remedy_file}, then rerun install."
            )
        if edge_ip in parsed:
            raise PreflightViolation(
                f"WEB_EDGE_IP={edge_ip} (from {edge_ip_origin}) is inside "
                f"COMPOSE_IP_RANGE={raw_range} (from {origin}); set "
                f"COMPOSE_IP_RANGE={example_range} (inside COMPOSE_SUBNET={subnet} and "
                f"excluding WEB_EDGE_IP={edge_ip}) in {remedy_file}, then rerun install."
            )
        return parsed

@dataclass(frozen=True)
class DockerNetworkRecord:
    """One Docker network and its IPv4 IPAM, as reported by `docker network inspect`."""

    name: str
    subnets: tuple[ipaddress.IPv4Network, ...]
    project: str | None
    compose_network: str | None
    ip_ranges: tuple[ipaddress.IPv4Network, ...] = ()


@dataclass(frozen=True)
class DockerProbeOutcome:
    """Read-only Docker probe result; notices explain why a source was unavailable."""

    networks: tuple[DockerNetworkRecord, ...]
    address_pools: tuple[ipaddress.IPv4Network, ...]
    notices: tuple[str, ...]


@dataclass(frozen=True)
class HostRouteOutcome:
    """Host IPv4 routing table entries; notices explain why probing was unavailable."""

    routes: tuple[ipaddress.IPv4Network, ...]
    notices: tuple[str, ...]


class DockerNetworkInspector(Protocol):
    def collect(self) -> DockerProbeOutcome: ...


class HostRouteReader(Protocol):
    def collect(self) -> HostRouteOutcome: ...


@dataclass(frozen=True)
class CommandOutcome:
    """Result of one read-only probe command; failures never raise."""

    succeeded: bool
    stdout: str
    stderr: str
    failure: str


class CommandRunner(Protocol):
    def run(self, argv: Sequence[str]) -> CommandOutcome: ...


class ShellCommandRunner:
    """Runs probe commands with a timeout and converts failures into an outcome."""

    def __init__(self, timeout_seconds: float = 20.0) -> None:
        self._timeout_seconds = timeout_seconds

    def run(self, argv: Sequence[str]) -> CommandOutcome:
        command = list(argv)
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=self._timeout_seconds,
            )
        except FileNotFoundError:
            return CommandOutcome(False, "", "", f"{command[0]}: command not found")
        except subprocess.TimeoutExpired:
            return CommandOutcome(
                False, "", "", f"{' '.join(command)} timed out after {self._timeout_seconds}s"
            )
        except OSError as error:
            return CommandOutcome(False, "", "", f"{' '.join(command)}: {error}")
        if completed.returncode != 0:
            detail = completed.stderr.strip() or f"exited with status {completed.returncode}"
            return CommandOutcome(False, completed.stdout, completed.stderr, detail)
        return CommandOutcome(True, completed.stdout, completed.stderr, "")


class DefaultNetworkInspector:
    """Reads Docker networks and daemon address pools without modifying them."""

    def __init__(
        self, docker_command: str = "docker", runner: CommandRunner | None = None
    ) -> None:
        self._docker_command = docker_command
        self._runner: CommandRunner = runner or ShellCommandRunner()

    def collect(self) -> DockerProbeOutcome:
        listing = self._runner.run([self._docker_command, "network", "ls", "--format", "{{.Name}}"])
        if not listing.succeeded:
            notice = (
                f"cannot query the Docker daemon ({listing.failure}); skipped Docker network "
                "and address-pool conflict checks"
            )
            return DockerProbeOutcome((), (), (notice,))
        names = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
        networks, network_notice = self._inspect_networks(names)
        pools, pool_notice = self._address_pools()
        notices = tuple(notice for notice in (network_notice, pool_notice) if notice)
        return DockerProbeOutcome(networks, pools, notices)

    def _inspect_networks(
        self, names: Sequence[str]
    ) -> tuple[tuple[DockerNetworkRecord, ...], str | None]:
        if not names:
            return (), None
        inspection = self._runner.run([self._docker_command, "network", "inspect", *names])
        if not inspection.succeeded:
            return (), (
                f"unable to inspect Docker networks ({inspection.failure}); skipped Docker "
                "network conflict check"
            )
        try:
            raw_networks = json.loads(inspection.stdout)
        except json.JSONDecodeError as error:
            return (), f"unable to parse Docker network inspection output ({error})"
        if not isinstance(raw_networks, list):
            return (), "unexpected Docker network inspection output; skipped network conflict check"
        records = tuple(
            record
            for raw in raw_networks
            if isinstance(raw, dict)
            if (record := self._parse_network(raw)) is not None
        )
        return records, None

    def _parse_network(self, raw: Mapping[str, object]) -> DockerNetworkRecord | None:
        name = raw.get("Name")
        if not isinstance(name, str) or not name:
            return None
        labels = raw.get("Labels")
        project = labels.get("com.docker.compose.project") if isinstance(labels, dict) else None
        compose_network = (
            labels.get("com.docker.compose.network") if isinstance(labels, dict) else None
        )
        ipam = raw.get("IPAM")
        config = ipam.get("Config") if isinstance(ipam, dict) else None
        subnets: list[ipaddress.IPv4Network] = []
        ip_ranges: list[ipaddress.IPv4Network] = []
        if isinstance(config, list):
            for entry in config:
                if not isinstance(entry, dict):
                    continue
                raw_subnet = entry.get("Subnet")
                if isinstance(raw_subnet, str) and raw_subnet:
                    try:
                        parsed = ipaddress.ip_network(raw_subnet, strict=False)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, ipaddress.IPv4Network):
                        subnets.append(parsed)
                raw_range = entry.get("IPRange")
                if isinstance(raw_range, str) and raw_range:
                    try:
                        parsed_range = ipaddress.ip_network(raw_range, strict=False)
                    except ValueError:
                        parsed_range = None
                    if isinstance(parsed_range, ipaddress.IPv4Network):
                        ip_ranges.append(parsed_range)
        return DockerNetworkRecord(
            name=name,
            subnets=tuple(subnets),
            project=project if isinstance(project, str) else None,
            compose_network=compose_network if isinstance(compose_network, str) else None,
            ip_ranges=tuple(ip_ranges),
        )

    def _address_pools(self) -> tuple[tuple[ipaddress.IPv4Network, ...], str | None]:
        info = self._runner.run([self._docker_command, "info", "--format", "{{json .}}"])
        if not info.succeeded:
            return (), (
                f"unable to read Docker daemon information ({info.failure}); skipped daemon "
                "address-pool conflict check"
            )
        try:
            payload = json.loads(info.stdout)
        except json.JSONDecodeError as error:
            return (), (
                f"unable to parse Docker daemon information ({error}); skipped daemon "
                "address-pool conflict check"
            )
        if not isinstance(payload, dict):
            return (), (
                "unexpected Docker daemon information; skipped daemon address-pool conflict check"
            )
        raw_pools = payload.get("DefaultAddressPools")
        if not isinstance(raw_pools, list):
            return (), None
        pools: list[ipaddress.IPv4Network] = []
        for raw_pool in raw_pools:
            if not isinstance(raw_pool, dict):
                continue
            base = raw_pool.get("Base")
            if not isinstance(base, str) or not base:
                continue
            try:
                parsed = ipaddress.ip_network(base, strict=False)
            except ValueError:
                continue
            if isinstance(parsed, ipaddress.IPv4Network):
                pools.append(parsed)
        return tuple(pools), None


class HostRouteTable:
    """IPv4 networks parsed from the host routing table outputs."""

    def __init__(self, networks: Sequence[ipaddress.IPv4Network]) -> None:
        self._networks = tuple(networks)

    @property
    def networks(self) -> tuple[ipaddress.IPv4Network, ...]:
        return self._networks

    @classmethod
    def from_ip_route_output(cls, output: str) -> HostRouteTable:
        networks: list[ipaddress.IPv4Network] = []
        for line in output.splitlines():
            tokens = line.strip().split()
            if not tokens or tokens[0] == "default":
                continue
            destination = tokens[0]
            try:
                if "/" in destination:
                    parsed = ipaddress.ip_network(destination, strict=False)
                else:
                    address = ipaddress.ip_address(destination)
                    if not isinstance(address, ipaddress.IPv4Address):
                        continue
                    parsed = ipaddress.ip_network(f"{address}/32", strict=False)
            except ValueError:
                continue
            if (
                isinstance(parsed, ipaddress.IPv4Network)
                and parsed.prefixlen >= MIN_CONFLICTING_ROUTE_PREFIX
            ):
                networks.append(parsed)
        return cls(networks)

    @classmethod
    def from_netstat_output(cls, output: str) -> HostRouteTable:
        networks: list[ipaddress.IPv4Network] = []
        for line in output.splitlines():
            tokens = line.strip().split()
            if not tokens:
                continue
            destination = tokens[0]
            if destination in {"Routing", "Internet:", "Destination"} or not (
                _NETSTAT_DESTINATION.match(destination)
            ):
                continue
            parsed = cls._parse_bsd_destination(destination)
            if parsed is not None and parsed.prefixlen >= MIN_CONFLICTING_ROUTE_PREFIX:
                networks.append(parsed)
        return cls(networks)

    @classmethod
    def _parse_bsd_destination(cls, destination: str) -> ipaddress.IPv4Network | None:
        address_part, _, prefix_part = destination.partition("/")
        octets = [part for part in address_part.split(".") if part != ""]
        if not 1 <= len(octets) <= 4:
            return None
        try:
            numbers = [int(octet) for octet in octets]
        except ValueError:
            return None
        if any(number < 0 or number > 255 for number in numbers):
            return None
        padded = numbers + [0] * (4 - len(numbers))
        while len(padded) < 4:
            padded.append(0)
        default_prefix = 32 if len(numbers) == 4 else len(numbers) * 8
        prefix = int(prefix_part) if prefix_part else default_prefix
        if not 0 <= prefix <= 32:
            return None
        rendered = ".".join(str(part) for part in padded)
        try:
            return ipaddress.ip_network(f"{rendered}/{prefix}", strict=False)
        except ValueError:
            return None


class DefaultRouteReader:
    """Reads the host IPv4 routing table read-only from ip or netstat."""

    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._runner: CommandRunner = runner or ShellCommandRunner()

    def collect(self) -> HostRouteOutcome:
        attempts = (
            (["ip", "-4", "route", "show"], HostRouteTable.from_ip_route_output),
            (["netstat", "-rn", "-f", "inet"], HostRouteTable.from_netstat_output),
        )
        failures: list[str] = []
        for command, parser in attempts:
            outcome = self._runner.run(command)
            if outcome.succeeded:
                table = parser(outcome.stdout)
                return HostRouteOutcome(table.networks, ())
            failures.append(f"{' '.join(command)}: {outcome.failure}")
        notice = (
            "host routing table is unavailable ("
            + "; ".join(failures)
            + "); skipped host route conflict check"
        )
        return HostRouteOutcome((), (notice,))


class FreeSubnetFinder:
    """Finds a free private /24 suggestion that avoids all known occupied networks."""

    def __init__(self, occupied: Sequence[ipaddress.IPv4Network]) -> None:
        self._occupied = tuple(occupied)

    def find(self) -> tuple[ipaddress.IPv4Network, ipaddress.IPv4Address]:
        for second_octet in range(50, 60):
            for third_octet in range(0, 256):
                candidate = ipaddress.ip_network(f"10.{second_octet}.{third_octet}.0/24")
                if any(candidate.overlaps(network) for network in self._occupied):
                    continue
                return candidate, candidate.network_address + 2
        fallback = ipaddress.ip_network(DEFAULT_SUGGESTED_SUBNET)
        return fallback, fallback.network_address + 2


@dataclass(frozen=True)
class PreflightReport:
    """Outcome of evaluating one deployment's Compose edge subnet settings."""

    passed: bool
    summary: str
    failures: tuple[str, ...]
    notices: tuple[str, ...]


class SubnetPreflight:
    """Validates the Compose edge subnet and checks it against read-only probes."""

    def __init__(
        self,
        environment: DeployEnvironment,
        inspector: DockerNetworkInspector,
        route_reader: HostRouteReader,
        project_name: str,
        remedy_file: Path,
        ignore_project_networks: bool = False,
    ) -> None:
        self._environment = environment
        self._inspector = inspector
        self._route_reader = route_reader
        self._project_name = project_name
        self._remedy_file = remedy_file
        self._ignore_project_networks = ignore_project_networks

    def evaluate(self) -> PreflightReport:
        try:
            configuration = SubnetConfiguration.resolve(self._environment, self._remedy_file)
        except PreflightViolation as error:
            return PreflightReport(
                passed=False,
                summary=f"preflight failed: {error}",
                failures=(str(error),),
                notices=(),
            )
        docker_outcome = self._inspector.collect()
        route_outcome = self._route_reader.collect()
        notices = docker_outcome.notices + route_outcome.notices
        suggestion = self._suggestion(docker_outcome, route_outcome)
        failures = self._network_conflicts(configuration, docker_outcome, suggestion)
        address_pool_notices = self._address_pool_notices(
            configuration, docker_outcome, suggestion
        )
        failures.extend(
            self._host_route_conflicts(configuration, docker_outcome, route_outcome, suggestion)
        )
        if failures:
            return PreflightReport(
                passed=False,
                summary=f"preflight failed: COMPOSE_SUBNET={configuration.subnet} is not usable",
                failures=tuple(failures),
                notices=notices + tuple(address_pool_notices),
            )
        return PreflightReport(
            passed=True,
            summary=(
                f"preflight: COMPOSE_SUBNET={configuration.subnet} "
                f"COMPOSE_IP_RANGE={configuration.ip_range} "
                f"WEB_EDGE_IP={configuration.edge_ip} is available for the compose edge network"
            ),
            failures=(),
            notices=notices + tuple(address_pool_notices),
        )

    def _occupied_networks(
        self, docker_outcome: DockerProbeOutcome, route_outcome: HostRouteOutcome
    ) -> list[ipaddress.IPv4Network]:
        occupied: list[ipaddress.IPv4Network] = []
        for network in docker_outcome.networks:
            occupied.extend(network.subnets)
        occupied.extend(docker_outcome.address_pools)
        occupied.extend(route_outcome.routes)
        return occupied

    def _suggestion(
        self, docker_outcome: DockerProbeOutcome, route_outcome: HostRouteOutcome
    ) -> tuple[ipaddress.IPv4Network, ipaddress.IPv4Address]:
        return FreeSubnetFinder(self._occupied_networks(docker_outcome, route_outcome)).find()

    def _is_reusable_edge(
        self, network: DockerNetworkRecord, configuration: SubnetConfiguration
    ) -> bool:
        expected_name = f"{self._project_name}_edge"
        return (
            network.name == expected_name
            and network.project == self._project_name
            and network.compose_network == "edge"
            and network.subnets == (configuration.subnet,)
            and network.ip_ranges == (configuration.ip_range,)
        )

    def _belongs_to_project(self, network: DockerNetworkRecord) -> bool:
        if network.project == self._project_name:
            return True
        return network.name in {
            f"{self._project_name}_edge",
            f"{self._project_name}_default",
            f"{self._project_name}_internal",
        }

    def _network_conflicts(
        self,
        configuration: SubnetConfiguration,
        docker_outcome: DockerProbeOutcome,
        suggestion: tuple[ipaddress.IPv4Network, ipaddress.IPv4Address],
    ) -> list[str]:
        failures: list[str] = []
        example_subnet, example_edge_ip = suggestion
        expected_name = f"{self._project_name}_edge"
        for network in docker_outcome.networks:
            if self._ignore_project_networks and self._belongs_to_project(network):
                continue
            is_project_edge = network.name == expected_name or (
                network.project == self._project_name and network.compose_network == "edge"
            )
            overlapping = [
                entry for entry in network.subnets if entry.overlaps(configuration.subnet)
            ]
            if not overlapping and not is_project_edge:
                continue
            if is_project_edge and self._is_reusable_edge(network, configuration):
                continue
            shown = (
                ", ".join(str(entry) for entry in overlapping)
                if overlapping
                else ", ".join(str(entry) for entry in network.subnets)
            )
            if is_project_edge:
                existing_range = (
                    ", ".join(str(entry) for entry in network.ip_ranges)
                    if network.ip_ranges
                    else "none"
                )
                failures.append(
                    f"existing Compose edge network '{network.name}' for project "
                    f"'{self._project_name}' already uses subnet {shown} with dynamic ip_range "
                    f"{existing_range}, which conflicts with COMPOSE_SUBNET="
                    f"{configuration.subnet} and COMPOSE_IP_RANGE={configuration.ip_range}; "
                    f"align {self._remedy_file} with the existing network (set COMPOSE_SUBNET, "
                    "COMPOSE_IP_RANGE and WEB_EDGE_IP inside it), or remove it with "
                    f"'docker network rm {network.name}' before reinstalling."
                )
            else:
                example_range = SubnetConfiguration.recommended_range(
                    example_subnet, example_edge_ip
                )
                failures.append(
                    f"COMPOSE_SUBNET={configuration.subnet} overlaps existing Docker network "
                    f"'{network.name}' ({shown}); edit {self._remedy_file} and set "
                    f"COMPOSE_SUBNET={example_subnet}, COMPOSE_IP_RANGE={example_range} and "
                    f"WEB_EDGE_IP={example_edge_ip}, then rerun install."
                )
        return failures

    def _address_pool_notices(
        self,
        configuration: SubnetConfiguration,
        docker_outcome: DockerProbeOutcome,
        suggestion: tuple[ipaddress.IPv4Network, ipaddress.IPv4Address],
    ) -> list[str]:
        notices: list[str] = []
        example_subnet, example_edge_ip = suggestion
        for pool in docker_outcome.address_pools:
            if not pool.overlaps(configuration.subnet):
                continue
            example_range = SubnetConfiguration.recommended_range(
                example_subnet, example_edge_ip
            )
            notices.append(
                f"COMPOSE_SUBNET={configuration.subnet} overlaps the Docker daemon default "
                f"address pool {pool}; an explicit compose subnet is allowed, but Docker may "
                "allocate this range to networks without an explicit subnet. If that happens, "
                f"edit {self._remedy_file} and set COMPOSE_SUBNET={example_subnet}, "
                f"COMPOSE_IP_RANGE={example_range} and WEB_EDGE_IP={example_edge_ip}, or adjust "
                "default-address-pools in the daemon configuration."
            )
        return notices

    def _host_route_conflicts(
        self,
        configuration: SubnetConfiguration,
        docker_outcome: DockerProbeOutcome,
        route_outcome: HostRouteOutcome,
        suggestion: tuple[ipaddress.IPv4Network, ipaddress.IPv4Address],
    ) -> list[str]:
        docker_subnets = {
            subnet for network in docker_outcome.networks for subnet in network.subnets
        }
        example_subnet, example_edge_ip = suggestion
        failures: list[str] = []
        for route in route_outcome.routes:
            if route in docker_subnets:
                continue
            if not route.overlaps(configuration.subnet):
                continue
            example_range = SubnetConfiguration.recommended_range(
                example_subnet, example_edge_ip
            )
            failures.append(
                f"COMPOSE_SUBNET={configuration.subnet} overlaps a host route {route}; edit "
                f"{self._remedy_file} and set COMPOSE_SUBNET={example_subnet}, "
                f"COMPOSE_IP_RANGE={example_range} and WEB_EDGE_IP={example_edge_ip} so the "
                "compose edge network does not collide with host/VPN routes."
            )
        return failures


class PreflightCommand:
    """CLI entry point invoked by the offline installer before any container starts."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(
            description="Preflight COMPOSE_SUBNET against Docker networks and host routes"
        )
        parser.add_argument("--package", default="")
        parser.add_argument("--install-dir", default="")
        parser.add_argument("--env-file", action="append", default=[])
        parser.add_argument(
            "--ignore-project-networks",
            action="store_true",
            help=(
                "ignore Docker networks owned by COMPOSE_PROJECT_NAME (upgrade/rollback "
                "recreates the project networks from the target compose file)"
            ),
        )
        args = parser.parse_args(self._argv)
        install_dir = Path(args.install_dir) if args.install_dir else Path.cwd()
        package = Path(args.package) if args.package else None
        environment = DeployEnvironment.resolve(
            self._environment_files(package, install_dir, args.env_file),
            os.environ,
        )
        project_name, _ = environment.lookup("COMPOSE_PROJECT_NAME", DEFAULT_PROJECT_NAME)
        report = SubnetPreflight(
            environment,
            DefaultNetworkInspector(),
            DefaultRouteReader(),
            project_name,
            install_dir / ".env",
            ignore_project_networks=args.ignore_project_networks,
        ).evaluate()
        for notice in report.notices:
            print(f"preflight notice: {notice}", file=sys.stderr)
        if not report.passed:
            for failure in report.failures:
                print(f"preflight failed: {failure}", file=sys.stderr)
            return 1
        print(report.summary)
        return 0

    @staticmethod
    def _environment_files(
        package: Path | None, install_dir: Path, overrides: Sequence[str]
    ) -> list[Path]:
        files: list[Path] = []
        installed_env = install_dir / ".env"
        if installed_env.is_file():
            files.append(installed_env)
        else:
            example_candidates = []
            if package is not None:
                example_candidates.append(package / ".env.example")
            script_root = Path(__file__).resolve().parents[2]
            example_candidates.append(script_root / ".env.example")
            for candidate in example_candidates:
                if candidate.is_file():
                    files.append(candidate)
                    break
        files.extend(Path(override) for override in overrides)
        return files


def main(argv: list[str] | None = None) -> int:
    return PreflightCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())

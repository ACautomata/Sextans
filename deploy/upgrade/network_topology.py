"""Compare the Compose network topology of an installed stack and a target package.

Upgrading an existing installation can change the Compose network topology (for
example moving a pinned IPAM subnet from the implicit ``default`` network to
``edge`` and pinning ``web`` to a static address). Compose cannot reconcile that
rewiring while containers are attached, so ``upgrade.sh`` and ``rollback.sh``
compare this projection first and recreate the stack from the previous
definitions when the topology changed.

The projection includes each network's IPAM ``subnet`` and ``ip_range`` entries
so adding or changing the dynamic range is detected just like a subnet change.

It also exposes the static web address reservation used by install.sh and the
topology rebuild paths: Compose assigns dynamic container addresses from the
network's declared ``ip_range`` (or the subnet's lowest free address when
``ip_range`` is omitted), so a statically addressed web container can lose its
address to an infrastructure container that starts first. The reservation
subcommand uses the declared/explicit ``COMPOSE_IP_RANGE`` when present or
otherwise chooses a range excluding the static address, and validates that the
range is inside the subnet and excludes the web address. ``check-network-ipam``
validates an existing Docker network's IPAM configuration before install.sh
reuses it.

Only the standard library is used so the module can run from a verified offline
package or an installed deployment tree via ``python3 -m upgrade.network_topology``.
Comparison exit codes: 0 = unchanged, 10 = changed, 2 = read/parse failure.
Reservation exit codes: 0 = printed, 4 = no static web address, 2 = failure.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

TOPOLOGY_UNCHANGED = 0
TOPOLOGY_CHANGED = 10
TOPOLOGY_FAILED = 2
RESERVATION_FOUND = 0
RESERVATION_NOT_REQUIRED = 4

DOTENV_ASSIGNMENT = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
KEY_PATTERN = re.compile(r"^([A-Za-z0-9_.-]+):(?:\s+(.*))?$")
VARIABLE_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
VARIABLE_OPERATORS = (":-", ":?", ":+", "-", "?", "+")
BOOLEAN_TRUE = frozenset({"true", "yes", "on", "1"})
BOOLEAN_FALSE = frozenset({"false", "no", "off", "0"})
EMPTY_VALUES = frozenset({"", "{}", "[]", "null", "~"})


class TopologyError(Exception):
    """A Compose file or env file could not be read or projected safely."""


class DotenvValues:
    """KEY=VALUE entries parsed from one Compose env file."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)

    def items(self) -> Mapping[str, str]:
        return dict(self._values)

    @classmethod
    def read(cls, path: Path) -> DotenvValues:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise TopologyError(f"cannot read env file {path}: {error}") from error
        return cls.parse(text)

    @classmethod
    def parse(cls, text: str) -> DotenvValues:
        values: dict[str, str] = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = DOTENV_ASSIGNMENT.match(line)
            if not match:
                continue
            values[match.group(1)] = cls._clean_value(match.group(2))
        return cls(values)

    @classmethod
    def _clean_value(cls, raw: str) -> str:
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


class ComposeVariables:
    """Compose interpolation: process env overrides env files overrides defaults."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)

    @classmethod
    def from_sources(
        cls, env_files: Sequence[Path], process: Mapping[str, str]
    ) -> ComposeVariables:
        values: dict[str, str] = {}
        for path in env_files:
            values.update(DotenvValues.read(Path(path)).items())
        for name, value in process.items():
            if value == "":
                continue
            values[name] = value
        return cls(values)

    def expand(self, text: str) -> str:
        result: list[str] = []
        index = 0
        while index < len(text):
            char = text[index]
            if char != "$":
                result.append(char)
                index += 1
                continue
            if index + 1 >= len(text):
                raise TopologyError(f"malformed variable reference in {text!r}: trailing '$'")
            following = text[index + 1]
            if following == "$":
                result.append("$")
                index += 2
                continue
            if following == "{":
                closing = self._closing_brace(text, index + 2)
                result.append(self._expand_braced(text[index + 2 : closing]))
                index = closing + 1
                continue
            match = VARIABLE_NAME_PATTERN.match(text, index + 1)
            if match is None:
                raise TopologyError(f"invalid variable reference in {text!r} at {index}")
            result.append(self._values.get(match.group(0), ""))
            index = match.end()
        return "".join(result)

    def _closing_brace(self, text: str, start: int) -> int:
        depth = 1
        index = start
        while index < len(text):
            if text.startswith("${", index):
                depth += 1
                index += 2
                continue
            if text[index] == "}":
                depth -= 1
                if depth == 0:
                    return index
            index += 1
        raise TopologyError(f"unterminated variable reference in {text!r}")

    def _expand_braced(self, inner: str) -> str:
        match = VARIABLE_NAME_PATTERN.match(inner)
        if match is None:
            raise TopologyError(f"invalid variable reference ${{{inner}}}")
        name = match.group(0)
        remainder = inner[match.end() :]
        if not remainder:
            return self._values.get(name, "")
        operator = next(
            (item for item in VARIABLE_OPERATORS if remainder.startswith(item)), None
        )
        if operator is None:
            raise TopologyError(f"unsupported variable expression ${{{inner}}}")
        operand = remainder[len(operator) :]
        value = self._values.get(name)
        if operator == ":-":
            return value if value else self._expand_text(operand)
        if operator == "-":
            return value if value is not None else self._expand_text(operand)
        if operator == ":+":
            return self._expand_text(operand) if value else ""
        if operator == "+":
            return self._expand_text(operand) if value is not None else ""
        if operator == ":?":
            if not value:
                raise TopologyError(f"required variable {name} is unset or empty: {operand}")
            return value
        if value is None:
            raise TopologyError(f"required variable {name} is unset: {operand}")
        return value

    def _expand_text(self, text: str) -> str:
        return self.expand(text)

    def lookup(self, name: str) -> str | None:
        value = self._values.get(name)
        return value if value else None


@dataclass(frozen=True)
class NetworkDefinition:
    """One top-level Compose network and its IPAM projection."""

    name: str
    internal: bool
    subnets: tuple[str, ...]
    ip_ranges: tuple[str, ...] = ()


@dataclass(frozen=True)
class NetworkMembership:
    """One service attachment to a Compose network, including a static IPv4 address."""

    network: str
    ipv4_address: str | None


@dataclass(frozen=True)
class ServiceNetworks:
    """The Compose networks one service is attached to."""

    service: str
    memberships: tuple[NetworkMembership, ...]


@dataclass(frozen=True)
class NetworkTopology:
    """Network topology projection of a Compose file."""

    networks: tuple[NetworkDefinition, ...]
    services: tuple[ServiceNetworks, ...]


@dataclass(frozen=True)
class WebAddressReservation:
    """The static web address and a dynamic ip-range that cannot assign it."""

    network: str
    subnet: str
    ip_range: str
    address: str

    def render(self) -> str:
        return f"{self.network} {self.subnet} {self.ip_range} {self.address}"

    @classmethod
    def from_topology(
        cls, topology: NetworkTopology, requested_ip_range: str | None = None
    ) -> WebAddressReservation | None:
        web = next(
            (service for service in topology.services if service.service == "web"), None
        )
        if web is None:
            return None
        static_memberships = [
            membership
            for membership in web.memberships
            if membership.ipv4_address is not None and membership.ipv4_address != ""
        ]
        if not static_memberships:
            return None
        if len(static_memberships) > 1:
            raise TopologyError("web service has more than one static IPv4 address")
        membership = static_memberships[0]
        network = next(
            (item for item in topology.networks if item.name == membership.network), None
        )
        if network is None:
            raise TopologyError(
                f"web static address references undefined network '{membership.network}'"
            )
        try:
            address = ipaddress.IPv4Address(membership.ipv4_address)
        except ValueError as error:
            raise TopologyError(
                f"invalid web IPv4 address '{membership.ipv4_address}'"
            ) from error
        subnet = cls._subnet(network, address)
        if network.ip_ranges:
            if len(network.ip_ranges) > 1:
                raise TopologyError(
                    f"network '{network.name}' defines more than one ip_range"
                )
            dynamic = cls._dynamic_range(network.ip_ranges[0], network.name, subnet, address)
        elif requested_ip_range:
            dynamic = cls._dynamic_range(
                requested_ip_range, network.name, subnet, address
            )
        else:
            dynamic = cls._excluding_range(network, subnet, address)
        return cls(
            network=network.name,
            subnet=str(subnet),
            ip_range=str(dynamic),
            address=str(address),
        )

    @classmethod
    def _dynamic_range(
        cls,
        raw_range: str,
        network_name: str,
        subnet: ipaddress.IPv4Network,
        address: ipaddress.IPv4Address,
    ) -> ipaddress.IPv4Network:
        try:
            if "/" not in raw_range:
                raise ValueError("missing prefix length")
            parsed = ipaddress.ip_network(raw_range, strict=True)
            if not isinstance(parsed, ipaddress.IPv4Network):
                raise ValueError("IPv6 ranges are not supported by the Compose IPv4 IPAM")
        except ValueError as error:
            raise TopologyError(
                f"COMPOSE_IP_RANGE={raw_range!r} on network '{network_name}' is not a "
                f"valid IPv4 CIDR network ({error})"
            ) from error
        if not parsed.subnet_of(subnet):
            raise TopologyError(
                f"COMPOSE_IP_RANGE={raw_range} on network '{network_name}' is outside "
                f"COMPOSE_SUBNET={subnet}; set COMPOSE_IP_RANGE inside {subnet} and "
                f"excluding web address {address}"
            )
        if address in parsed:
            raise TopologyError(
                f"COMPOSE_IP_RANGE={raw_range} on network '{network_name}' contains web "
                f"address {address}; set COMPOSE_IP_RANGE inside {subnet} and excluding {address}"
            )
        return parsed

    @classmethod
    def _excluding_range(
        cls,
        network: NetworkDefinition,
        subnet: ipaddress.IPv4Network,
        address: ipaddress.IPv4Address,
    ) -> ipaddress.IPv4Network:
        try:
            halves = list(subnet.subnets(new_prefix=subnet.prefixlen + 1))
        except ValueError as error:
            raise TopologyError(
                f"network '{network.name}' subnet {subnet} cannot be split into a dynamic range"
            ) from error
        dynamic = next((half for half in halves if address not in half), None)
        if dynamic is None:
            raise TopologyError(
                f"network '{network.name}' subnet {subnet} cannot exclude web address {address}"
            )
        return dynamic

    @classmethod
    def _subnet(
        cls, network: NetworkDefinition, address: ipaddress.IPv4Address
    ) -> ipaddress.IPv4Network:
        candidates: list[ipaddress.IPv4Network] = []
        for text in network.subnets:
            if not text:
                continue
            try:
                parsed = ipaddress.ip_network(text, strict=False)
            except ValueError as error:
                raise TopologyError(
                    f"invalid subnet {text!r} on network '{network.name}'"
                ) from error
            if isinstance(parsed, ipaddress.IPv4Network) and address in parsed:
                candidates.append(parsed)
        if not candidates:
            raise TopologyError(
                f"web address {address} is not inside any subnet on network '{network.name}'"
            )
        if len(candidates) > 1:
            raise TopologyError(
                f"web address {address} matches multiple subnets on network '{network.name}'"
            )
        subnet = candidates[0]
        if address in {subnet.network_address, subnet.broadcast_address}:
            raise TopologyError(
                f"web address {address} is not a usable host address on network '{network.name}'"
            )
        return subnet

@dataclass(frozen=True)
class ComposeLine:
    """One comment-stripped, non-blank line of a Compose file."""

    number: int
    indent: int
    text: str


@dataclass(frozen=True)
class ComposeSection:
    """A top-level Compose section with its inline value and child lines."""

    header_number: int
    inline_value: str
    lines: tuple[ComposeLine, ...]


@dataclass(frozen=True)
class MappingEntry:
    """One key of a YAML block mapping with its inline value and nested lines."""

    name: str
    value: str
    number: int
    lines: tuple[ComposeLine, ...]


class ComposeTopologyParser:
    """Extracts the network topology projection from Compose YAML text."""

    def __init__(self, variables: ComposeVariables) -> None:
        self._variables = variables

    def parse(self, text: str) -> NetworkTopology:
        sections = self._top_level_sections(self._prepare_lines(text))
        services_section = self._required_section(sections, "services")
        networks_section = self._required_section(sections, "networks")
        self._require_block_section(services_section, "services")
        self._require_block_section(networks_section, "networks")
        networks = self._parse_networks(networks_section)
        services = self._parse_services(services_section)
        return NetworkTopology(tuple(networks), tuple(services))

    def _required_section(
        self, sections: Mapping[str, ComposeSection], name: str
    ) -> ComposeSection:
        section = sections.get(name)
        if section is None:
            raise TopologyError(f"compose file is missing the top-level '{name}' section")
        return section

    def _require_block_section(self, section: ComposeSection, name: str) -> None:
        if section.inline_value not in {"", "{}"}:
            raise TopologyError(
                f"line {section.header_number}: inline top-level '{name}' mapping is not supported"
            )

    def _prepare_lines(self, text: str) -> list[ComposeLine]:
        prepared: list[ComposeLine] = []
        for number, raw in enumerate(text.splitlines(), start=1):
            leading = len(raw) - len(raw.lstrip(" "))
            whitespace = raw[: len(raw) - len(raw.lstrip(" \t"))]
            if "\t" in whitespace:
                raise TopologyError(f"line {number}: tabs are not supported for indentation")
            content = self._strip_comment(raw[leading:]).rstrip()
            if not content.strip():
                continue
            prepared.append(ComposeLine(number, leading, content))
        if not prepared:
            raise TopologyError("compose file is empty")
        return prepared

    def _strip_comment(self, text: str) -> str:
        quote: str | None = None
        for index, char in enumerate(text):
            if quote is not None:
                if char == quote:
                    quote = None
                continue
            if char in {"'", '"'}:
                quote = char
                continue
            if char == "#" and (index == 0 or text[index - 1] in {" ", "\t"}):
                return text[:index]
        return text

    def _top_level_sections(
        self, lines: Sequence[ComposeLine]
    ) -> dict[str, ComposeSection]:
        headers = [line for line in lines if line.indent == 0]
        if not headers:
            raise TopologyError("compose file has no top-level mapping keys")
        sections: dict[str, ComposeSection] = {}
        for position, header in enumerate(headers):
            match = KEY_PATTERN.match(header.text)
            if match is None:
                raise TopologyError(f"line {header.number}: expected a top-level mapping key")
            name = match.group(1)
            inline_value = (match.group(2) or "").strip()
            end = headers[position + 1].number if position + 1 < len(headers) else None
            body = tuple(
                line
                for line in lines
                if line.indent > 0
                and line.number > header.number
                and (end is None or line.number < end)
            )
            sections[name] = ComposeSection(header.number, inline_value, body)
        return sections

    def _block_entries(self, lines: Sequence[ComposeLine], context: str) -> list[MappingEntry]:
        if not lines:
            return []
        child_indent = min(line.indent for line in lines)
        entries: list[MappingEntry] = []
        seen_key = False
        index = 0
        while index < len(lines):
            line = lines[index]
            if line.indent > child_indent:
                if not seen_key:
                    raise TopologyError(f"line {line.number}: unexpected indentation in {context}")
                index += 1
                continue
            if line.indent < child_indent:
                raise TopologyError(f"line {line.number}: unexpected indentation in {context}")
            if line.text.startswith("-"):
                if not seen_key:
                    raise TopologyError(
                        f"line {line.number}: expected mapping entries in {context}"
                    )
                index += 1
                continue
            match = KEY_PATTERN.match(line.text)
            if match is None:
                raise TopologyError(f"line {line.number}: expected a mapping key in {context}")
            end = index + 1
            while end < len(lines) and lines[end].indent > child_indent:
                end += 1
            entries.append(
                MappingEntry(
                    name=match.group(1),
                    value=(match.group(2) or "").strip(),
                    number=line.number,
                    lines=tuple(lines[index + 1 : end]),
                )
            )
            seen_key = True
            index = end
        return entries

    def _parse_networks(self, section: ComposeSection) -> list[NetworkDefinition]:
        networks = [
            self._parse_network(entry)
            for entry in self._block_entries(section.lines, "top-level networks")
        ]
        return sorted(networks, key=lambda network: network.name)

    def _parse_network(self, entry: MappingEntry) -> NetworkDefinition:
        name = self._unquote(entry.name)
        if entry.value not in EMPTY_VALUES:
            raise TopologyError(
                f"line {entry.number}: unsupported inline network definition for '{name}'"
            )
        internal = False
        subnets: list[str] = []
        ip_ranges: list[str] = []
        if entry.value == "" and entry.lines:
            for child in self._block_entries(entry.lines, f"network '{name}'"):
                if child.name == "internal":
                    internal = self._parse_boolean(child.value, child.number)
                elif child.name == "ipam":
                    subnets, ip_ranges = self._parse_ipam(child, name)
        return NetworkDefinition(name, internal, tuple(subnets), tuple(ip_ranges))

    def _parse_boolean(self, raw: str, line_number: int) -> bool:
        normalized = self._unquote(raw.strip()).lower()
        if normalized in BOOLEAN_TRUE:
            return True
        if normalized in BOOLEAN_FALSE:
            return False
        raise TopologyError(f"line {line_number}: invalid boolean value '{raw}'")

    def _parse_ipam(
        self, entry: MappingEntry, network_name: str
    ) -> tuple[list[str], list[str]]:
        if entry.value not in EMPTY_VALUES:
            raise TopologyError(
                f"line {entry.number}: unsupported inline ipam definition for '{network_name}'"
            )
        for child in self._block_entries(entry.lines, f"ipam of network '{network_name}'"):
            if child.name == "config":
                return self._parse_ipam_config(child, network_name)
        return [], []

    def _parse_ipam_config(
        self, entry: MappingEntry, network_name: str
    ) -> tuple[list[str], list[str]]:
        if entry.value not in {"", "[]"}:
            raise TopologyError(
                f"line {entry.number}: unsupported inline ipam config for '{network_name}'"
            )
        lines = list(entry.lines)
        if not lines:
            return [], []
        item_indent = min(line.indent for line in lines)
        subnets: list[str] = []
        ip_ranges: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if line.indent != item_indent or not line.text.startswith("-"):
                raise TopologyError(
                    f"line {line.number}: expected an ipam config list item for '{network_name}'"
                )
            end = index + 1
            while end < len(lines) and lines[end].indent > item_indent:
                end += 1
            inline = line.text[1:].strip()
            if inline:
                for key, value in self._inline_mapping(inline, line.number).items():
                    if key == "subnet":
                        subnets.append(self._resolve(value))
                    elif key == "ip_range":
                        ip_ranges.append(self._resolve(value))
            for child in self._block_entries(
                tuple(lines[index + 1 : end]), f"ipam config of network '{network_name}'"
            ):
                if child.name == "subnet":
                    subnets.append(self._resolve(child.value))
                elif child.name == "ip_range":
                    ip_ranges.append(self._resolve(child.value))
            index = end
        return subnets, ip_ranges

    def _parse_services(self, section: ComposeSection) -> list[ServiceNetworks]:
        services = [
            self._parse_service(entry)
            for entry in self._block_entries(section.lines, "top-level services")
        ]
        return sorted(services, key=lambda service: service.service)

    def _parse_service(self, entry: MappingEntry) -> ServiceNetworks:
        name = self._unquote(entry.name)
        if entry.value not in EMPTY_VALUES:
            raise TopologyError(
                f"line {entry.number}: unsupported inline service definition for '{name}'"
            )
        memberships: tuple[NetworkMembership, ...] | None = None
        if entry.value == "" and entry.lines:
            for child in self._block_entries(entry.lines, f"service '{name}'"):
                if child.name == "networks":
                    memberships = self._parse_service_networks(child, name)
        if memberships is None:
            memberships = (NetworkMembership("default", None),)
        return ServiceNetworks(name, memberships)

    def _parse_service_networks(
        self, entry: MappingEntry, service_name: str
    ) -> tuple[NetworkMembership, ...]:
        raw = entry.value.strip()
        if raw.startswith("[") or raw.startswith("{"):
            return self._parse_flow_service_networks(entry, service_name)
        if raw in {"null", "~", "{}", "[]"}:
            return (NetworkMembership("default", None),)
        if raw != "":
            raise TopologyError(
                f"line {entry.number}: unsupported networks syntax for service '{service_name}'"
            )
        if not entry.lines:
            return (NetworkMembership("default", None),)
        memberships = [
            self._parse_block_membership(child, service_name)
            for child in self._block_entries(
                entry.lines, f"networks of service '{service_name}'"
            )
        ]
        return tuple(sorted(memberships, key=lambda member: member.network))

    def _parse_flow_service_networks(
        self, entry: MappingEntry, service_name: str
    ) -> tuple[NetworkMembership, ...]:
        raw = entry.value.strip()
        if raw.startswith("["):
            if not raw.endswith("]"):
                raise TopologyError(
                    f"line {entry.number}: unterminated networks list for '{service_name}'"
                )
            inner = raw[1:-1].strip()
            if not inner:
                return (NetworkMembership("default", None),)
            memberships = [
                NetworkMembership(self._resolve(item), None)
                for item in self._split_flow(inner)
            ]
            return tuple(sorted(memberships, key=lambda member: member.network))
        if not raw.endswith("}"):
            raise TopologyError(
                f"line {entry.number}: unterminated networks mapping for '{service_name}'"
            )
        inner = raw[1:-1].strip()
        if not inner:
            return (NetworkMembership("default", None),)
        memberships = []
        for item in self._split_flow(inner):
            name, value = self._split_key_value(item, entry.number)
            memberships.append(
                NetworkMembership(
                    self._resolve(name),
                    self._flow_member_address(value, entry.number),
                )
            )
        return tuple(sorted(memberships, key=lambda member: member.network))

    def _parse_block_membership(
        self, entry: MappingEntry, service_name: str
    ) -> NetworkMembership:
        name = self._resolve(entry.name)
        raw = entry.value.strip()
        if raw.startswith("{"):
            return NetworkMembership(name, self._flow_member_address(raw, entry.number))
        if raw not in {"", "null", "~"}:
            raise TopologyError(
                f"line {entry.number}: unsupported networks entry for service '{service_name}'"
            )
        address: str | None = None
        if entry.value == "" and entry.lines:
            for child in self._block_entries(
                entry.lines, f"networks of service '{service_name}'"
            ):
                if child.name == "ipv4_address":
                    resolved = self._resolve(child.value)
                    if not resolved:
                        raise TopologyError(
                            f"line {child.number}: ipv4_address requires a value"
                        )
                    address = resolved
        return NetworkMembership(name, address)

    def _flow_member_address(self, raw: str, line_number: int) -> str | None:
        value = raw.strip()
        if value in EMPTY_VALUES:
            return None
        if not (value.startswith("{") and value.endswith("}")):
            raise TopologyError(f"line {line_number}: unsupported networks entry '{raw}'")
        inner = value[1:-1].strip()
        if not inner:
            return None
        address: str | None = None
        for item in self._split_flow(inner):
            key, item_value = self._split_key_value(item, line_number)
            if key == "ipv4_address":
                resolved = self._resolve(item_value)
                if not resolved:
                    raise TopologyError(f"line {line_number}: ipv4_address requires a value")
                address = resolved
        return address

    def _inline_mapping(self, text: str, line_number: int) -> dict[str, str]:
        value = text.strip()
        if value.startswith("{") and value.endswith("}"):
            value = value[1:-1].strip()
        if not value:
            return {}
        mapping: dict[str, str] = {}
        for item in self._split_flow(value):
            key, item_value = self._split_key_value(item, line_number)
            mapping[self._unquote(key)] = item_value
        return mapping

    def _split_key_value(self, text: str, line_number: int) -> tuple[str, str]:
        quote: str | None = None
        depth = 0
        for index, char in enumerate(text):
            if quote is not None:
                if char == quote:
                    quote = None
                continue
            if char in {"'", '"'}:
                quote = char
                continue
            if char in "{[(":
                depth += 1
                continue
            if char in "}])":
                depth -= 1
                continue
            if char == ":" and depth == 0:
                return text[:index].strip(), text[index + 1 :].strip()
        raise TopologyError(f"line {line_number}: expected 'key: value' in '{text}'")

    def _split_flow(self, text: str) -> list[str]:
        items: list[str] = []
        quote: str | None = None
        depth = 0
        start = 0
        for index, char in enumerate(text):
            if quote is not None:
                if char == quote:
                    quote = None
                continue
            if char in {"'", '"'}:
                quote = char
                continue
            if char in "{[(":
                depth += 1
                continue
            if char in "}])":
                depth -= 1
                continue
            if char == "," and depth == 0:
                items.append(text[start:index].strip())
                start = index + 1
        tail = text[start:].strip()
        if tail:
            items.append(tail)
        return [item for item in items if item]

    def _resolve(self, raw: str) -> str:
        return self._variables.expand(self._unquote(raw.strip())).strip()

    def _unquote(self, raw: str) -> str:
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            return value[1:-1]
        return value


class TopologyComparison:
    """Human-readable differences between installed and target network topologies."""

    def __init__(self, installed: NetworkTopology, target: NetworkTopology) -> None:
        self._installed = installed
        self._target = target

    def reasons(self) -> tuple[str, ...]:
        reasons = list(self._network_differences())
        reasons.extend(self._service_differences())
        return tuple(reasons)

    def _network_differences(self) -> list[str]:
        installed = {network.name: network for network in self._installed.networks}
        target = {network.name: network for network in self._target.networks}
        reasons: list[str] = []
        for name in sorted(set(installed) | set(target)):
            before = installed.get(name)
            after = target.get(name)
            if before is None and after is not None:
                reasons.append(f"network '{name}' added")
                continue
            if after is None and before is not None:
                reasons.append(f"network '{name}' removed")
                continue
            if before is None or after is None:
                continue
            if before.internal != after.internal:
                reasons.append(
                    f"network '{name}' internal changed from {self._boolean(before.internal)} "
                    f"to {self._boolean(after.internal)}"
                )
            if before.subnets != after.subnets:
                reasons.append(self._subnet_reason(name, before.subnets, after.subnets))
            if before.ip_ranges != after.ip_ranges:
                reasons.append(self._ip_range_reason(name, before.ip_ranges, after.ip_ranges))
        return reasons

    def _ip_range_reason(
        self, name: str, before: tuple[str, ...], after: tuple[str, ...]
    ) -> str:
        if not before:
            return f"network '{name}' ip_range added: {', '.join(after)}"
        if not after:
            return f"network '{name}' ip_range removed: {', '.join(before)}"
        return (
            f"network '{name}' ip_range changed from {', '.join(before)} "
            f"to {', '.join(after)}"
        )

    def _subnet_reason(
        self, name: str, before: tuple[str, ...], after: tuple[str, ...]
    ) -> str:
        if not before:
            return f"network '{name}' ipam subnet added: {', '.join(after)}"
        if not after:
            return f"network '{name}' ipam subnet removed: {', '.join(before)}"
        return (
            f"network '{name}' ipam subnet changed from {', '.join(before)} "
            f"to {', '.join(after)}"
        )

    def _service_differences(self) -> list[str]:
        installed = {
            service.service: self._membership_map(service) for service in self._installed.services
        }
        target = {
            service.service: self._membership_map(service) for service in self._target.services
        }
        reasons: list[str] = []
        for name in sorted(set(installed) | set(target)):
            before = installed.get(name)
            after = target.get(name)
            if before is None and after is not None:
                reasons.append(f"service '{name}' added")
                continue
            if after is None and before is not None:
                reasons.append(f"service '{name}' removed")
                continue
            if before is None or after is None or before == after:
                continue
            if set(before) == set(after):
                for network in sorted(before):
                    if before[network] == after[network]:
                        continue
                    reasons.append(
                        f"service '{name}' ipv4_address on network '{network}' changed from "
                        f"{self._address(before[network])} to {self._address(after[network])}"
                    )
            else:
                reasons.append(
                    f"service '{name}' networks changed from {self._render_memberships(before)} "
                    f"to {self._render_memberships(after)}"
                )
        return reasons

    def _membership_map(self, service: ServiceNetworks) -> dict[str, str | None]:
        return {member.network: member.ipv4_address for member in service.memberships}

    def _address(self, value: str | None) -> str:
        return value if value else "none"

    def _render_memberships(self, memberships: Mapping[str, str | None]) -> str:
        rendered: list[str] = []
        for network in sorted(memberships):
            address = memberships[network]
            rendered.append(f"{network} (ipv4_address={address})" if address else network)
        return "[" + ", ".join(rendered) + "]"

    def _boolean(self, value: bool) -> str:
        return "true" if value else "false"


class NetworkIpamCheck:
    """Validates an existing Docker network's IPAM against expected compose values."""

    def __init__(
        self,
        network: str,
        ipam_json: str,
        expected_subnet: str,
        expected_ip_range: str,
    ) -> None:
        self._network = network
        self._ipam_json = ipam_json
        self._expected_subnet = expected_subnet
        self._expected_ip_range = expected_ip_range

    def run(self) -> int:
        try:
            expected_subnet = ipaddress.ip_network(self._expected_subnet, strict=False)
            expected_range = ipaddress.ip_network(self._expected_ip_range, strict=False)
        except ValueError as error:
            print(f"network ipam check failed: {error}", file=sys.stderr)
            return TOPOLOGY_FAILED
        if not isinstance(expected_subnet, ipaddress.IPv4Network) or not isinstance(
            expected_range, ipaddress.IPv4Network
        ):
            print("network ipam check failed: IPv6 networks are not supported", file=sys.stderr)
            return TOPOLOGY_FAILED
        try:
            payload = json.loads(self._ipam_json)
        except json.JSONDecodeError as error:
            print(f"network ipam check failed: {error}", file=sys.stderr)
            return TOPOLOGY_FAILED
        actual_subnet, actual_range = self._actual_config(payload)
        if actual_subnet == expected_subnet and actual_range == expected_range:
            return 0
        print(
            f"existing network '{self._network}' ipam does not match expected "
            f"COMPOSE_SUBNET={expected_subnet} COMPOSE_IP_RANGE={expected_range}: "
            f"found subnet={actual_subnet or 'none'} ip_range={actual_range or 'none'}; "
            f"remove it with 'docker network rm {self._network}' (after stopping containers "
            "using it) or align COMPOSE_SUBNET/COMPOSE_IP_RANGE with the existing network, "
            "then rerun install.",
            file=sys.stderr,
        )
        return TOPOLOGY_FAILED

    def _actual_config(
        self, payload: object
    ) -> tuple[ipaddress.IPv4Network | None, ipaddress.IPv4Network | None]:
        if not isinstance(payload, list) or len(payload) != 1:
            return None, None
        entry = payload[0]
        if not isinstance(entry, dict):
            return None, None
        raw_subnet = entry.get("Subnet")
        raw_range = entry.get("IPRange")
        subnet = self._ipv4_network(raw_subnet)
        ip_range = self._ipv4_network(raw_range)
        return subnet, ip_range

    def _ipv4_network(self, value: object) -> ipaddress.IPv4Network | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            parsed = ipaddress.ip_network(value, strict=False)
        except ValueError:
            return None
        return parsed if isinstance(parsed, ipaddress.IPv4Network) else None


class TopologyCommand:
    """CLI comparing the Compose network topology of installed and target files."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(
            prog="network_topology",
            description="Compare Compose network topology or reserve the static web address",
        )
        subparsers = parser.add_subparsers(dest="command", required=True)
        compare = subparsers.add_parser("compare", help="compare two docker-compose.yml files")
        compare.add_argument("--installed", required=True)
        compare.add_argument("--target", required=True)
        compare.add_argument("--env-file", action="append", default=[])
        address = subparsers.add_parser(
            "web-address",
            help="print the static web address reservation and dynamic ip-range",
        )
        address.add_argument("--compose", required=True)
        address.add_argument("--env-file", action="append", default=[])
        check_ipam = subparsers.add_parser(
            "check-network-ipam",
            help="verify an existing Docker network's subnet and ip_range before reuse",
        )
        check_ipam.add_argument("--network", required=True)
        check_ipam.add_argument("--ipam", required=True)
        check_ipam.add_argument("--subnet", required=True)
        check_ipam.add_argument("--ip-range", required=True)
        args = parser.parse_args(self._argv)
        if args.command == "web-address":
            return self._run_web_address(args)
        if args.command == "check-network-ipam":
            return NetworkIpamCheck(
                args.network, args.ipam, args.subnet, args.ip_range
            ).run()
        return self._run_compare(args)

    def _run_compare(self, args: argparse.Namespace) -> int:
        try:
            variables = ComposeVariables.from_sources(
                [Path(path) for path in args.env_file], os.environ
            )
            topology_parser = ComposeTopologyParser(variables)
            installed = topology_parser.parse(
                Path(args.installed).read_text(encoding="utf-8")
            )
            target = topology_parser.parse(Path(args.target).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, TopologyError) as error:
            print(f"network topology comparison failed: {error}", file=sys.stderr)
            return TOPOLOGY_FAILED
        reasons = TopologyComparison(installed, target).reasons()
        if not reasons:
            print("network topology unchanged")
            return TOPOLOGY_UNCHANGED
        print("network topology changed: " + "; ".join(reasons))
        return TOPOLOGY_CHANGED

    def _run_web_address(self, args: argparse.Namespace) -> int:
        try:
            variables = ComposeVariables.from_sources(
                [Path(path) for path in args.env_file], os.environ
            )
            topology = ComposeTopologyParser(variables).parse(
                Path(args.compose).read_text(encoding="utf-8")
            )
            reservation = WebAddressReservation.from_topology(
                topology, variables.lookup("COMPOSE_IP_RANGE")
            )
        except (OSError, UnicodeDecodeError, TopologyError) as error:
            print(f"web address reservation failed: {error}", file=sys.stderr)
            return TOPOLOGY_FAILED
        if reservation is None:
            return RESERVATION_NOT_REQUIRED
        print(reservation.render())
        return RESERVATION_FOUND


def main(argv: list[str] | None = None) -> int:
    return TopologyCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import math
import re
from typing import Any

from sextans.contracts import InterfaceDescriptor

from runtime.app.presentation.model import (
    PresentationRuleContext,
    PresentationViolation,
    SourceToolResult,
)
from runtime.app.presentation.program import ProgramCalls

ASSIGNMENT_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\S.*?)\s*$")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NUMBER_TOKEN = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
FIELD_TOKEN = re.compile(
    r'["\']?([A-Za-z_][A-Za-z0-9_]*)["\']?\s*:\s*'
    r'("(?:\\.|[^"\\])*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)'
)


class ConformerProgramParser:
    """Extracts literal atoms/bonds arrays (direct or via identifier assignments)."""

    def __init__(self) -> None:
        self._calls = ProgramCalls()

    def array_literal(self, program: str, fragment: str) -> str | None:
        text = fragment.strip()
        if text.startswith("[") and text.endswith("]"):
            return text
        if IDENTIFIER.fullmatch(text):
            value = self._array_assignments(program).get(text)
            if value is not None:
                return value
        return None

    def is_literal_array(self, program: str, fragment: str) -> bool:
        return self.array_literal(program, fragment) is not None

    def parse_atoms(
        self, program: str, fragment: str
    ) -> list[dict[str, Any]] | None:
        items = self._object_items(program, fragment)
        if items is None:
            return None
        atoms: list[dict[str, Any]] = []
        for fields in items:
            element = self._string(fields.get("element"))
            x = self._number(fields.get("x"))
            y = self._number(fields.get("y"))
            z = self._number(fields.get("z"))
            if not element or x is None or y is None or z is None:
                return None
            atoms.append({"element": element, "x": x, "y": y, "z": z})
        return atoms

    def parse_bonds(
        self, program: str, fragment: str
    ) -> list[tuple[int, int, float]] | None:
        items = self._object_items(program, fragment)
        if items is None:
            return None
        bonds: list[tuple[int, int, float]] = []
        for fields in items:
            a = self._number(fields.get("a"))
            b = self._number(fields.get("b"))
            order = self._number(fields.get("order"))
            if a is None or b is None or order is None or order <= 0:
                return None
            if not a.is_integer() or not b.is_integer():
                return None
            bonds.append((int(a), int(b), order))
        return bonds

    def _object_items(
        self, program: str, fragment: str
    ) -> list[dict[str, str]] | None:
        array = self.array_literal(program, fragment)
        if array is None:
            return None
        inner = array[1:-1].strip()
        if not inner:
            return []
        items: list[dict[str, str]] = []
        for item in self._calls.split_array_items(inner):
            fields = self._object_fields(item)
            if fields is None:
                return None
            items.append(fields)
        return items

    def _array_assignments(self, program: str) -> dict[str, str]:
        result: dict[str, str] = {}
        for line in program.splitlines():
            match = ASSIGNMENT_LINE.match(line)
            if not match:
                continue
            value = match.group(2).strip()
            if value.startswith("[") and value.endswith("]"):
                result[match.group(1)] = value
        return result

    def _object_fields(self, fragment: str) -> dict[str, str] | None:
        text = fragment.strip()
        if not (text.startswith("{") and text.endswith("}")):
            return None
        inner = text[1:-1]
        fields: dict[str, str] = {}
        cursor = 0
        for match in FIELD_TOKEN.finditer(inner):
            if inner[cursor : match.start()].strip(" \t,"):
                return None
            fields[match.group(1)] = match.group(2)
            cursor = match.end()
        if inner[cursor:].strip(" \t,"):
            return None
        return fields

    def _string(self, token: str | None) -> str | None:
        if token is None or not (token.startswith('"') and token.endswith('"')):
            return None
        literal = self._calls.string_literal(token)
        if literal is None:
            return None
        stripped = literal.strip()
        return stripped or None

    def _number(self, token: str | None) -> float | None:
        if token is None or NUMBER_TOKEN.fullmatch(token) is None:
            return None
        value = float(token)
        return value if math.isfinite(value) else None


class ConformerSourceExtractor:
    """Collects authoritative conformer atoms/bonds from archived source results."""

    def collect(
        self, source_results: tuple[SourceToolResult, ...]
    ) -> list[tuple[list[dict[str, Any]], list[tuple[int, int, float]]]]:
        collected: list[tuple[list[dict[str, Any]], list[tuple[int, int, float]]]] = []
        for result in source_results:
            results_list = self._results_list(result.output)
            if results_list is None:
                continue
            for item in results_list:
                if not isinstance(item, dict):
                    continue
                conformer = item.get("conformer")
                if not isinstance(conformer, dict):
                    continue
                raw_atoms = conformer.get("atoms")
                if not isinstance(raw_atoms, list) or not raw_atoms:
                    continue
                atoms = self._atoms(raw_atoms)
                if atoms is None:
                    continue
                bonds = self._bonds(conformer.get("bonds"))
                collected.append((atoms, bonds or []))
        return collected

    def _results_list(self, output: Any) -> list[Any] | None:
        if not isinstance(output, dict):
            return None
        for candidate in (output, output.get("data"), output.get("output")):
            if isinstance(candidate, dict) and isinstance(candidate.get("results"), list):
                return candidate["results"]
        return None

    def _atoms(self, raw_atoms: list[Any]) -> list[dict[str, Any]] | None:
        atoms: list[dict[str, Any]] = []
        for raw in raw_atoms:
            if not isinstance(raw, dict):
                return None
            element = raw.get("element")
            x, y, z = raw.get("x"), raw.get("y"), raw.get("z")
            if not isinstance(element, str) or not element.strip():
                return None
            if not all(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(float(value))
                for value in (x, y, z)
            ):
                return None
            atoms.append(
                {"element": element.strip(), "x": float(x), "y": float(y), "z": float(z)}
            )
        return atoms

    def _bonds(self, raw_bonds: Any) -> list[tuple[int, int, float]] | None:
        if not isinstance(raw_bonds, list):
            return []
        bonds: list[tuple[int, int, float]] = []
        for raw in raw_bonds:
            if not isinstance(raw, dict):
                continue
            a, b, order = raw.get("a"), raw.get("b"), raw.get("order")
            if (
                isinstance(a, (int, float)) and not isinstance(a, bool)
                and isinstance(b, (int, float)) and not isinstance(b, bool)
                and isinstance(order, (int, float)) and not isinstance(order, bool)
            ):
                bonds.append((int(a), int(b), float(order)))
        return bonds


class ConformerCoordinateRule:
    """Hard-denies Molecule3D coordinates or bonds that diverge from source conformers.

    Reads only the source results already fetched read-only by PresentationGate
    into PresentationRuleContext.presentation.source_results; never performs I/O.
    Empty-atom calls represent missing-conformer explanations and carry no
    coordinates to compare. Non-literal expressions are left to the transcript
    classifier which receives the same archived source results.
    """

    COMPONENT = "Molecule3D"
    TOLERANCE = 1e-6

    def __init__(self) -> None:
        self._parser = ConformerProgramParser()
        self._extractor = ConformerSourceExtractor()
        self._calls = ProgramCalls()

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        calls = self._calls.calls(descriptor.program, self.COMPONENT)
        if not calls:
            return None
        authoritative = self._extractor.collect(context.presentation.source_results)
        for arguments in calls:
            atom_fragment = arguments[0].strip() if arguments and arguments[0].strip() else "[]"
            atoms = self._parser.parse_atoms(descriptor.program, atom_fragment)
            if atoms is None:
                if self._parser.is_literal_array(descriptor.program, atom_fragment):
                    return self._invalid_parameters("原子坐标")
                continue
            if not atoms:
                continue
            bonds: list[tuple[int, int, float]] | None = None
            if len(arguments) > 1 and arguments[1].strip():
                bond_fragment = arguments[1].strip()
                if self._parser.is_literal_array(descriptor.program, bond_fragment):
                    bonds = self._parser.parse_bonds(descriptor.program, bond_fragment)
                    if bonds is None:
                        return self._invalid_parameters("化学键")
            if not self._matches_any(atoms, bonds, authoritative):
                return PresentationViolation(
                    rule="interface_conformer",
                    code="CONFORMER_COORDINATE_MISMATCH",
                    message=(
                        "三维分子视图的构象坐标与来源查询记录中的权威构象不一致，"
                        "请逐字转写来源结果中的原子与化学键"
                    ),
                )
        return None

    def _matches_any(
        self,
        atoms: list[dict[str, Any]],
        bonds: list[tuple[int, int, float]] | None,
        authoritative: list[tuple[list[dict[str, Any]], list[tuple[int, int, float]]]],
    ) -> bool:
        for ref_atoms, ref_bonds in authoritative:
            if not self._same_atoms(atoms, ref_atoms):
                continue
            if bonds is not None and not self._same_bonds(bonds, ref_bonds):
                continue
            return True
        return False

    def _same_atoms(
        self, left: list[dict[str, Any]], right: list[dict[str, Any]]
    ) -> bool:
        if len(left) != len(right):
            return False
        for a, b in zip(left, right, strict=True):
            if a["element"] != b["element"]:
                return False
            if any(
                abs(a[key] - b[key]) > self.TOLERANCE for key in ("x", "y", "z")
            ):
                return False
        return True

    def _same_bonds(
        self,
        left: list[tuple[int, int, float]],
        right: list[tuple[int, int, float]],
    ) -> bool:
        return self._bond_key(left) == self._bond_key(right)

    def _bond_key(
        self, bonds: list[tuple[int, int, float]]
    ) -> tuple[tuple[int, int, float], ...]:
        return tuple(
            sorted((min(a, b), max(a, b), round(order, 4)) for a, b, order in bonds)
        )

    def _invalid_parameters(self, label: str) -> PresentationViolation:
        return PresentationViolation(
            rule="interface_conformer",
            code="CONFORMER_PARAMETER_INVALID",
            message=f"三维分子视图的{label}参数格式无效，请按来源构象逐字转写",
        )


__all__ = ["ConformerCoordinateRule"]

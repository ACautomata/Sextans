from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from sextans.contracts import (
    ArtifactPayloadError,
    ArtifactPayloadRules,
    ArtifactType,
    RankCandidate,
    RankCandidatesInput,
    RankCriteria,
)
from sextans.contracts.properties import SUPPORTED_PROPERTIES

ATOMIC_WEIGHTS: dict[str, float] = {
    "H": 1.008,
    "He": 4.003,
    "Li": 6.94,
    "Be": 9.012,
    "B": 10.81,
    "C": 12.011,
    "N": 14.007,
    "O": 15.999,
    "F": 18.998,
    "Ne": 20.18,
    "Na": 22.99,
    "Mg": 24.305,
    "Al": 26.982,
    "Si": 28.085,
    "P": 30.974,
    "S": 32.06,
    "Cl": 35.45,
    "Ar": 39.948,
    "K": 39.098,
    "Ca": 40.078,
    "Sc": 44.956,
    "Ti": 47.867,
    "V": 50.942,
    "Cr": 51.996,
    "Mn": 54.938,
    "Fe": 55.845,
    "Co": 58.933,
    "Ni": 58.693,
    "Cu": 63.546,
    "Zn": 65.38,
    "Ga": 69.723,
    "Ge": 72.63,
    "As": 74.922,
    "Se": 78.971,
    "Br": 79.904,
    "Kr": 83.798,
    "Rb": 85.468,
    "Sr": 87.62,
    "Y": 88.906,
    "Zr": 91.224,
    "Nb": 92.906,
    "Mo": 95.95,
    "Ru": 101.07,
    "Rh": 102.91,
    "Pd": 106.42,
    "Ag": 107.87,
    "Cd": 112.41,
    "In": 114.82,
    "Sn": 118.71,
    "Sb": 121.76,
    "Te": 127.6,
    "I": 126.904,
    "Xe": 131.29,
    "Cs": 132.91,
    "Ba": 137.33,
    "La": 138.91,
    "Ce": 140.12,
    "Pr": 140.91,
    "Nd": 144.24,
    "Sm": 150.36,
    "Eu": 151.96,
    "Gd": 157.25,
    "Tb": 158.93,
    "Dy": 162.5,
    "Ho": 164.93,
    "Er": 167.26,
    "Tm": 168.93,
    "Yb": 173.05,
    "Lu": 174.97,
    "Hf": 178.49,
    "Ta": 180.95,
    "W": 183.84,
    "Re": 186.21,
    "Os": 190.23,
    "Ir": 192.22,
    "Pt": 195.08,
    "Au": 196.97,
    "Hg": 200.59,
    "Tl": 204.38,
    "Pb": 207.2,
    "Bi": 208.98,
}

TARGET_VALENCE: dict[str, int] = {
    "H": 1,
    "B": 3,
    "C": 4,
    "N": 3,
    "O": 2,
    "F": 1,
    "Si": 4,
    "P": 3,
    "S": 2,
    "Cl": 1,
    "Br": 1,
    "I": 1,
}

LOGP_CONTRIBUTIONS: dict[str, float] = {
    "C": 0.36,
    "N": -1.2,
    "O": -1.0,
    "S": 0.3,
    "P": -0.2,
    "F": 0.1,
    "Cl": 0.6,
    "Br": 0.9,
    "I": 1.1,
    "B": 0.0,
    "Si": 0.5,
}

ORGANIC_TWO_LETTER = ("Cl", "Br")
ORGANIC_AROMATIC = frozenset("bcnops")
ORGANIC_ALIPHATIC = frozenset("BCNOPSFI")
BOND_SYMBOLS: dict[str, float] = {
    "-": 1.0,
    "=": 2.0,
    "#": 3.0,
    ":": 1.5,
    "/": 1.0,
    "\\": 1.0,
}


class InvalidSmiles(ValueError):
    """Raised when a SMILES string cannot be parsed deterministically."""


class InvalidPropertyRequest(ValueError):
    """Raised when a property computation request is malformed."""


class RankRequest:
    """Validated rank_candidates or publish_ranked_candidates input."""

    def __init__(self, candidates: Any, criteria: Any) -> None:
        violations = ArtifactPayloadRules().rank_criteria_violations(
            criteria, artifact_type=ArtifactType.MOLECULE_CANDIDATES.value
        )
        if violations:
            raise ArtifactPayloadError(violations)
        try:
            parsed = RankCandidatesInput(candidates=candidates, criteria=criteria)
        except ValidationError as exc:
            raise InvalidPropertyRequest(self._describe(exc)) from exc
        self._candidates = list(parsed.candidates)
        self._criteria = parsed.criteria

    @property
    def candidates(self) -> list[RankCandidate]:
        return list(self._candidates)

    @property
    def criteria(self) -> RankCriteria:
        return self._criteria

    @staticmethod
    def _describe(exc: ValidationError) -> str:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first.get("loc", ())) or "参数"
        return f"查询参数不符合要求：{location} {first.get('msg', '')}".strip()


@dataclass(frozen=True)
class Atom:
    index: int
    element: str
    aromatic: bool
    bracket: bool
    explicit_h: int
    charge: int


@dataclass(frozen=True)
class Bond:
    a: int
    b: int
    order: float
    aromatic: bool = False


@dataclass
class Molecule:
    """A parsed molecule that owns every deterministic property rule."""

    atoms: tuple[Atom, ...]
    bonds: tuple[Bond, ...]
    ring_closures: int = 0
    _adjacency: tuple[tuple[int, ...], ...] = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self._adjacency:
            neighbours: list[list[int]] = [[] for _ in self.atoms]
            for bond in self.bonds:
                neighbours[bond.a].append(bond.b)
                neighbours[bond.b].append(bond.a)
            self._adjacency = tuple(tuple(sorted(items)) for items in neighbours)

    @classmethod
    def parse(cls, smiles: str) -> Molecule:
        return SmilesParser().parse(smiles)

    @staticmethod
    def _bond_order_sum(atom_index: int, bonds: tuple[Bond, ...]) -> float:
        total = 0.0
        for bond in bonds:
            if bond.a == atom_index or bond.b == atom_index:
                total += bond.order
        return total

    def implicit_hydrogens(self, atom: Atom) -> int:
        if atom.bracket:
            return 0
        order_sum = self._bond_order_sum(atom.index, self.bonds)
        target = TARGET_VALENCE.get(atom.element, 0)
        return max(0, round(target - order_sum))

    def total_hydrogens(self, atom: Atom) -> int:
        return self.implicit_hydrogens(atom) + atom.explicit_h

    def atom_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for atom in self.atoms:
            counts[atom.element] = counts.get(atom.element, 0) + 1
            hydrogens = self.total_hydrogens(atom)
            if hydrogens:
                counts["H"] = counts.get("H", 0) + hydrogens
        return counts

    def molecular_formula(self) -> str:
        counts = self.atom_counts()
        if "C" in counts:
            order = ["C"] + (["H"] if "H" in counts else [])
            order += sorted(element for element in counts if element not in {"C", "H"})
        else:
            order = sorted(counts)
        return "".join(
            f"{element}{counts[element] if counts[element] > 1 else ''}" for element in order
        )

    def molecular_weight(self) -> float:
        counts = self.atom_counts()
        weight = sum(ATOMIC_WEIGHTS[element] * count for element, count in counts.items())
        return round(weight, 2)

    def heavy_atom_count(self) -> float:
        return float(len(self.atoms))

    def hbd(self) -> float:
        return float(
            sum(
                1
                for atom in self.atoms
                if atom.element in {"N", "O"} and self.total_hydrogens(atom) > 0
            )
        )

    def hba(self) -> float:
        return float(sum(1 for atom in self.atoms if atom.element in {"N", "O"}))

    def tpsa(self) -> float:
        """Topological PSA using Ertl et al. (2000) Table 1 atom contributions.

        Reference: P. Ertl, B. Rohde, P. Selzer, J. Med. Chem. 2000, 43,
        3714-3717 (doi:10.1021/jm000942e), Table 1. Aromatic pyrrole-type
        [nH](:*):* contributes 15.79, aromatic [n](:*):* 12.89, aliphatic
        [NH](-*)-* 12.03, [NH2](-*)-* 26.02 and [N](-*)(-*)-* 3.24.
        """
        total = 0.0
        for atom in self.atoms:
            bonds = [bond for bond in self.bonds if atom.index in (bond.a, bond.b)]
            if atom.element == "O":
                if self.total_hydrogens(atom) > 0:
                    total += 20.23
                elif any(bond.order == 2.0 for bond in bonds):
                    total += 17.07
                else:
                    total += 9.23
            elif atom.element == "N":
                if atom.aromatic and self.total_hydrogens(atom) == 0:
                    total += 12.89
                elif atom.aromatic and self.total_hydrogens(atom) == 1:
                    total += 15.79
                elif any(bond.order == 3.0 for bond in bonds):
                    total += 23.79
                elif self.total_hydrogens(atom) >= 2:
                    total += 26.02
                elif self.total_hydrogens(atom) == 1:
                    total += 12.03
                else:
                    total += 3.24
        return round(total, 2)

    def logp(self) -> float:
        total = sum(LOGP_CONTRIBUTIONS.get(atom.element, 0.0) for atom in self.atoms)
        return round(total, 2)

    def homo_ev(self) -> float:
        homo = -8.6
        homo += 0.05 * sum(1 for atom in self.atoms if atom.aromatic)
        homo += 0.15 * sum(1 for atom in self.atoms if atom.element in {"O", "S"})
        homo += 0.1 * sum(1 for atom in self.atoms if atom.element == "N")
        homo += 0.05 * self.ring_closures
        for bond in self.bonds:
            elements = {self.atoms[bond.a].element, self.atoms[bond.b].element}
            if bond.order == 2.0 and elements == {"C"}:
                homo += 0.25
            elif bond.order == 3.0 or bond.order == 2.0:
                homo += 0.1
        return round(min(-5.0, max(-10.0, homo)), 2)

    def lumo_ev(self) -> float:
        lumo = 0.8
        lumo -= 0.05 * sum(1 for atom in self.atoms if atom.aromatic)
        lumo -= 0.15 * sum(1 for atom in self.atoms if atom.element == "N")
        lumo -= 0.1 * sum(
            1 for atom in self.atoms if atom.element in {"F", "Cl", "Br", "I"}
        )
        lumo -= 0.05 * self.ring_closures
        for bond in self.bonds:
            elements = {self.atoms[bond.a].element, self.atoms[bond.b].element}
            if bond.order == 2.0 and elements == {"C", "O"}:
                lumo -= 0.45
            elif bond.order == 2.0 and elements == {"O", "S"}:
                lumo -= 0.35
            elif bond.order == 2.0 and elements == {"O", "P"}:
                lumo -= 0.3
            elif bond.order == 2.0 and elements == {"C"}:
                lumo -= 0.25
            elif bond.order == 2.0:
                lumo -= 0.2
            elif bond.order == 3.0:
                lumo -= 0.35
        return round(min(2.0, max(-3.0, lumo)), 2)

    def _bond_in_ring(self, bond: Bond) -> bool:
        visited = {bond.a}
        queue = [bond.a]
        while queue:
            current = queue.pop()
            for neighbour in self._adjacency[current]:
                if (current == bond.a and neighbour == bond.b) or (
                    current == bond.b and neighbour == bond.a
                ):
                    continue
                if neighbour == bond.b:
                    return True
                if neighbour not in visited:
                    visited.add(neighbour)
                    queue.append(neighbour)
        return False

    def rotatable_bonds(self) -> float:
        count = 0
        for bond in self.bonds:
            if bond.order != 1.0 or bond.aromatic:
                continue
            if len(self._adjacency[bond.a]) < 2 or len(self._adjacency[bond.b]) < 2:
                continue
            if self._bond_in_ring(bond):
                continue
            count += 1
        return float(count)

    def property(self, name: str) -> float:
        if name not in SUPPORTED_PROPERTIES:
            raise InvalidPropertyRequest(f"不支持的性质：{name}")
        calculators = {
            "molecular_weight": self.molecular_weight,
            "homo_ev": self.homo_ev,
            "lumo_ev": self.lumo_ev,
            "logp": self.logp,
            "tpsa": self.tpsa,
            "hbd": self.hbd,
            "hba": self.hba,
            "rotatable_bonds": self.rotatable_bonds,
            "heavy_atom_count": self.heavy_atom_count,
        }
        return calculators[name]()

    def properties(self, names: list[str]) -> dict[str, float]:
        return {name: self.property(name) for name in names}


class SmilesParser:
    """Deterministic parser for the organic subset of SMILES used by battery electrolytes."""

    def parse(self, smiles: str) -> Molecule:
        if not isinstance(smiles, str) or not smiles.strip():
            raise InvalidSmiles("SMILES 不能为空")
        text = smiles.strip()
        atoms: list[Atom] = []
        bonds: list[Bond] = []
        branch_stack: list[tuple[int, int]] = []
        ring_openings: dict[int, tuple[int, float | None]] = {}
        current: int | None = None
        pending_bond: float | None = None
        ring_closures = 0
        index = 0
        while index < len(text):
            char = text[index]
            if char == "[":
                end = text.find("]", index)
                if end == -1:
                    raise InvalidSmiles("方括号未闭合")
                atom = self._parse_bracket(text[index + 1 : end], len(atoms))
                current = self._connect(atoms, bonds, current, atom, pending_bond)
                pending_bond = None
                index = end + 1
                continue
            if char in BOND_SYMBOLS:
                if pending_bond is not None:
                    raise InvalidSmiles("连续出现两个键符号")
                pending_bond = BOND_SYMBOLS[char]
                index += 1
                continue
            if char == ".":
                if pending_bond is not None:
                    raise InvalidSmiles("键符号后缺少原子")
                current = None
                index += 1
                continue
            if char == "(":
                if current is None:
                    raise InvalidSmiles("分支前缺少原子")
                branch_stack.append((current, len(atoms)))
                index += 1
                continue
            if char == ")":
                if not branch_stack:
                    raise InvalidSmiles("括号不匹配")
                if pending_bond is not None:
                    raise InvalidSmiles("键符号后缺少原子")
                opened_atom, opened_count = branch_stack.pop()
                if len(atoms) == opened_count:
                    raise InvalidSmiles("分支内缺少原子")
                current = opened_atom
                index += 1
                continue
            if char.isdigit() or char == "%":
                if current is None:
                    raise InvalidSmiles("环闭合前缺少原子")
                if char == "%":
                    if index + 2 >= len(text) or not text[index + 1 : index + 3].isdigit():
                        raise InvalidSmiles("无效的环闭合编号")
                    number = int(text[index + 1 : index + 3])
                    index += 3
                else:
                    number = int(char)
                    index += 1
                if number in ring_openings:
                    opened_atom, opened_bond = ring_openings.pop(number)
                    order = pending_bond or opened_bond
                    bonds.append(self._make_bond(atoms, opened_atom, current, order))
                    ring_closures += 1
                else:
                    ring_openings[number] = (current, pending_bond)
                pending_bond = None
                continue
            atom = self._parse_organic(text, index, len(atoms))
            if atom is None:
                raise InvalidSmiles(f"无法识别的字符：{char}")
            consumed = 2 if text[index : index + 2] in ORGANIC_TWO_LETTER else 1
            current = self._connect(atoms, bonds, current, atom, pending_bond)
            pending_bond = None
            index += consumed
        if pending_bond is not None:
            raise InvalidSmiles("键符号后缺少原子")
        if branch_stack:
            raise InvalidSmiles("括号不匹配")
        if ring_openings:
            raise InvalidSmiles("环闭合编号未配对")
        if not atoms:
            raise InvalidSmiles("SMILES 中没有原子")
        return Molecule(atoms=tuple(atoms), bonds=tuple(bonds), ring_closures=ring_closures)

    def _connect(
        self,
        atoms: list[Atom],
        bonds: list[Bond],
        current: int | None,
        atom: Atom,
        pending_bond: float | None,
    ) -> int:
        new_index = atom.index
        atoms.append(atom)
        if current is not None:
            bonds.append(self._make_bond(atoms, current, new_index, pending_bond))
        elif pending_bond is not None:
            raise InvalidSmiles("键符号前缺少原子")
        return new_index

    def _make_bond(
        self, atoms: list[Atom], left: int, right: int, order: float | None
    ) -> Bond:
        if left == right:
            raise InvalidSmiles("原子不能与自身成键")
        if order is None:
            aromatic = atoms[left].aromatic and atoms[right].aromatic
            return Bond(a=left, b=right, order=1.5 if aromatic else 1.0, aromatic=aromatic)
        return Bond(a=left, b=right, order=order, aromatic=order == 1.5)

    def _parse_organic(self, text: str, index: int, atom_index: int) -> Atom | None:
        pair = text[index : index + 2]
        if pair in ORGANIC_TWO_LETTER:
            return Atom(atom_index, pair, False, False, 0, 0)
        char = text[index]
        if char in ORGANIC_ALIPHATIC:
            return Atom(atom_index, char, False, False, 0, 0)
        if char in ORGANIC_AROMATIC:
            return Atom(atom_index, char.upper(), True, False, 0, 0)
        return None

    def _parse_bracket(self, content: str, atom_index: int) -> Atom:
        if not content:
            raise InvalidSmiles("方括号内为空")
        position = 0
        first = content[position]
        if first.islower():
            aromatic = True
            symbol = first.upper()
            position += 1
        elif first.isupper():
            aromatic = False
            symbol = first
            position += 1
            if position < len(content) and content[position].islower():
                candidate = symbol + content[position]
                if candidate in ATOMIC_WEIGHTS:
                    symbol = candidate
                    position += 1
        else:
            raise InvalidSmiles("方括号内元素符号无效")
        if symbol not in ATOMIC_WEIGHTS:
            raise InvalidSmiles(f"未知元素：{symbol}")
        while position < len(content) and content[position] == "@":
            position += 1
        explicit_h = 0
        if position < len(content) and content[position] == "H":
            position += 1
            digits = ""
            while position < len(content) and content[position].isdigit():
                digits += content[position]
                position += 1
            explicit_h = int(digits) if digits else 1
        charge = 0
        if position < len(content) and content[position] in "+-":
            sign_char = content[position]
            sign = 1 if sign_char == "+" else -1
            sign_count = 0
            while position < len(content) and content[position] == sign_char:
                sign_count += 1
                position += 1
            digits = ""
            while position < len(content) and content[position].isdigit():
                digits += content[position]
                position += 1
            if digits and sign_count > 1:
                raise InvalidSmiles(f"方括号内电荷无效：{content}")
            charge = sign * (int(digits) if digits else sign_count)
        if position != len(content):
            raise InvalidSmiles(f"方括号内无法识别的内容：{content[position:]}")
        return Atom(atom_index, symbol, aromatic, True, explicit_h, charge)

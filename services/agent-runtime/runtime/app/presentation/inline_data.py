"""Deterministic inline-data detection for free views, mirrored by the web adapter.

The detector is intentionally narrow so layout CSS and rendering scripts that
read ``window.__SEXTANS_DATA__`` pass: it flags decimal or bundled coordinate
records (numeric triples, x/y/z objects, XYZ/MOL coordinate lines), hand-built
atom literals and geometry buffers, SMILES-like literals, geometry generated in
the page from structure text (3Dmol ``addModel(..., "smi")``, browser-side
cheminformatics) and visible text holding scientific decimal values. The
TypeScript twin lives in ``apps/web/src/generative-ui/free-view/inline-data.ts``
and the two implementations must stay in step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class InlineDataFinding:
    """One inline-data category found in free-view HTML."""

    kind: str


class FreeViewInlineDataDetector:
    """Finds task data, scientific values, SMILES or coordinates embedded inline."""

    _SCRIPT_STYLE_BLOCK = re.compile(
        r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
    )
    _SVG_BLOCK = re.compile(r"<svg\b[^>]*>.*?</svg\s*>", re.IGNORECASE | re.DOTALL)
    _TAG = re.compile(r"<[^>]*>")
    _ENTITY = re.compile(r"&(?:#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);")

    _QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'|`([^`\\]*)`')
    _TRIPLE = re.compile(r"\[\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*\]")
    _XYZ_OBJECT = re.compile(
        r"\{\s*[\"']?x[\"']?\s*:\s*-?\d+\.\d+\s*,\s*[\"']?y[\"']?\s*:\s*-?\d+\.\d+\s*,"
        r"\s*[\"']?z[\"']?\s*:\s*-?\d+\.\d+\s*\}"
    )
    _VECTOR_CALL = re.compile(
        r"\b(?:Vector3|vec3|set)\s*\(\s*-?\d+\.\d+\s*,\s*-?\d+\.\d+\s*,\s*-?\d+\.\d+\s*\)"
    )
    _NESTED_NUMERIC_ARRAY = re.compile(
        r"\[\s*\[[^\[\]]*\d[^\[\]]*\]\s*,\s*\[[^\[\]]*\d[^\[\]]*\]"
    )
    _FLAT_NUMERIC_ARRAY = re.compile(
        r"\[\s*-?\d+(?:\.\d+)?(?:\s*,\s*-?\d+(?:\.\d+)?){3,}\s*\]"
    )
    _OBJECT_RECORD_PAIR = re.compile(r"\[\s*\{([^{}]*)\}\s*,\s*\{([^{}]*)\}")
    _NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
    _KEY_VALUE = re.compile(r"[A-Za-z_$][\w$]*\s*:|[\"'][^\"']+[\"']\s*:")
    _SCIENTIFIC_TEXT = re.compile(r"-?\d+\.\d{2,}")
    _ATOM_LITERAL = re.compile(
        r"""[\"'](?:Cl|Br|Si|H|C|N|O|S|P|F|I)[\"']\s*,\s*-?\d+(?:\.\d+)?\s*,"""
        r"""\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?"""
    )
    _ATOM_OBJECT = re.compile(
        r"""\{(?=[^{}]{0,200}(?:element|elem|symbol)\s*:\s*[\"'][A-Za-z]{1,2}[\"'])"""
        r"""(?=[^{}]{0,200}[\"']?x[\"']?\s*:\s*-?\d)"""
        r"""(?=[^{}]{0,200}[\"']?y[\"']?\s*:\s*-?\d)"""
        r"""(?=[^{}]{0,200}[\"']?z[\"']?\s*:\s*-?\d)[^{}]{0,220}\}"""
    )
    _FLOAT32_LITERAL = re.compile(r"new\s+Float32Array\s*\(\s*\[([^\]]*)\]\s*\)")
    _XYZ_LINE = re.compile(
        r"\b(?:Cl|Br|Si|H|C|N|O|S|P|F|I)\s+-?\d+\.\d{3,}\s+"
        r"-?\d+\.\d{3,}\s+-?\d+\.\d{3,}\b"
    )
    _MOL_COORDS = re.compile(
        r"-?\d+\.\d{3,}\s+-?\d+\.\d{3,}\s+-?\d+\.\d{3,}\s+"
        r"(?:Cl|Br|Si|H|C|N|O|S|P|F|I)\b"
    )
    _SCRIPT_BLOCK = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
    _SMILES_FORMAT_MODEL = re.compile(
        r"\baddModels?\s*\([^)]{0,300},\s*[\"'](?:smi|smiles)[\"']\s*\)", re.IGNORECASE
    )
    _SMILES_GEOMETRY_TOOL = re.compile(
        r"\b(?:RDKit|rdkit|MolFromSmiles|smilesToMol|SmilesParser|embedMolecule"
        r"|generate3DCoordinates)\b"
    )
    _SMILES_ALLOWED = re.compile(r"^[A-Za-z0-9@+\-\[\]()=#$%\\/]+$")
    _ATOM = re.compile(r"Cl|Br|Si|Se|Na|Li|Mg|Ca|Zn|Fe|Cu|Al|[BCNOPSFIbcnos]")
    _SMILES_PUNCTUATION = frozenset("0123456789()[]=#$@+-/%\\")
    _SMILES_STOPWORDS = frozenset(
        {"CSS", "FPS", "INFO", "BIOS", "SON", "CON", "ION", "COON", "ONION", "NOON"}
    )

    def detect(self, html: str) -> InlineDataFinding | None:
        if self._has_coordinates(html):
            return InlineDataFinding(kind="coordinates")
        if self._has_atom_literal(html):
            return InlineDataFinding(kind="atom_literal")
        if self._has_smiles_geometry(html):
            return InlineDataFinding(kind="smiles_geometry")
        if self._has_numeric_data_literal(html):
            return InlineDataFinding(kind="inline_data")
        if self._has_smiles(html):
            return InlineDataFinding(kind="smiles")
        if self._SCIENTIFIC_TEXT.search(self._visible_text(html)):
            return InlineDataFinding(kind="scientific_value")
        return None

    def _has_coordinates(self, html: str) -> bool:
        triples = list(self._TRIPLE.finditer(html))
        if len(triples) >= 2:
            return True
        for match in triples:
            digits = max(
                len(match.group(index).partition(".")[2]) for index in (1, 2, 3)
            )
            if digits >= 4:
                return True
        if self._XYZ_OBJECT.search(html) or self._VECTOR_CALL.search(html):
            return True
        return bool(self._XYZ_LINE.search(html) or self._MOL_COORDS.search(html))

    def _has_atom_literal(self, html: str) -> bool:
        if self._ATOM_LITERAL.search(html) or self._ATOM_OBJECT.search(html):
            return True
        for match in self._FLOAT32_LITERAL.finditer(html):
            if len(self._NUMBER.findall(match.group(1))) >= 6:
                return True
        return False

    def _has_smiles_geometry(self, html: str) -> bool:
        script = self._script_text(html)
        return bool(
            self._SMILES_FORMAT_MODEL.search(script)
            or self._SMILES_GEOMETRY_TOOL.search(script)
        )

    def _script_text(self, html: str) -> str:
        return " ".join(match.group(1) for match in self._SCRIPT_BLOCK.finditer(html))

    def _has_numeric_data_literal(self, html: str) -> bool:
        if self._NESTED_NUMERIC_ARRAY.search(html):
            return True
        for match in self._FLAT_NUMERIC_ARRAY.finditer(html):
            if "." in match.group(0):
                return True
        for match in self._OBJECT_RECORD_PAIR.finditer(html):
            first, second = match.group(1), match.group(2)
            if not self._KEY_VALUE.search(first) or not self._KEY_VALUE.search(second):
                continue
            numbers = self._NUMBER.findall(first) + self._NUMBER.findall(second)
            if len(numbers) >= 2:
                return True
        return False

    def _has_smiles(self, html: str) -> bool:
        for match in self._QUOTED.finditer(html):
            value = next((group for group in match.groups() if group is not None), "")
            if value and self._looks_like_smiles(value):
                return True
        for token in self._visible_text(html).split():
            cleaned = token.strip("，。；：、（）()[]{}<>\"'.,;:!")
            if self._looks_like_smiles(cleaned):
                return True
        return False

    def _looks_like_smiles(self, value: str) -> bool:
        token = value.strip()
        if not 3 <= len(token) <= 256:
            return False
        if self._SMILES_ALLOWED.fullmatch(token) is None:
            return False
        if token.upper() in self._SMILES_STOPWORDS:
            return False
        atoms = self._ATOM.findall(token)
        if len(atoms) < 2:
            return False
        remainder = self._ATOM.sub("", token)
        if any(char not in self._SMILES_PUNCTUATION for char in remainder):
            return False
        upper = [atom for atom in atoms if atom[0].isupper()]
        lower = [atom for atom in atoms if atom[0].islower()]
        has_digit = any(char.isdigit() for char in token)
        has_bracket = "[" in token or "]" in token
        has_bond = "=" in token or "#" in token
        has_branch = "(" in token and ")" in token
        if has_bracket:
            return True
        if len(upper) >= 2 and (has_digit or has_bond or has_branch):
            return True
        if len(upper) >= 3 and not lower:
            return True
        return len(lower) >= 4 and has_digit and not upper

    def _visible_text(self, html: str) -> str:
        text = self._SCRIPT_STYLE_BLOCK.sub(" ", html)
        text = self._SVG_BLOCK.sub(" ", text)
        text = self._TAG.sub(" ", text)
        return self._ENTITY.sub(" ", text)

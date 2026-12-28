from __future__ import annotations

import json
from typing import Any

from presentation_test_support import StaticSourceToolResultReader
from runtime.app.presentation import (
    PresentationContext,
    PresentationOutcome,
    ScriptedPresentationClassifier,
)
from runtime.app.presentation.model import SourceToolResult
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    PresentationDecision,
)

ATOMS = [
    {"element": "C", "x": -0.8595, "y": 0.0479, "z": -0.277},
    {"element": "O", "x": 1.539, "y": -0.1075, "z": -0.3412},
    {"element": "H", "x": -1.7188, "y": 0.3208, "z": 0.3417},
]
BONDS = [
    {"a": 0, "b": 1, "order": 1.0, "aromatic": False},
    {"a": 0, "b": 2, "order": 1.0},
]


class ConformerFixtureFactory:
    def atoms(self) -> list[dict[str, Any]]:
        return json.loads(json.dumps(ATOMS))

    def bonds(self) -> list[dict[str, Any]]:
        return json.loads(json.dumps(BONDS))

    def conformer(self) -> dict[str, Any]:
        return {
            "method": "rdkit-etkdg-v3-mmff94",
            "seed": 98859589,
            "units": "angstrom",
            "atoms": self.atoms(),
            "bonds": self.bonds(),
        }

    def source_output(self, *, envelope: bool = False) -> dict[str, Any]:
        output = {
            "schema_version": "1",
            "ok": True,
            "results": [
                {
                    "smiles": "CO",
                    "valid": True,
                    "molecular_formula": "CH4O",
                    "conformer": self.conformer(),
                    "conformer_error": None,
                }
            ],
            "summary": "共计算 1 个分子，成功 1 个，无效 0 个",
        }
        if envelope:
            return {"schema_version": "mcp.tool-result.v1", "data": output}
        return output

    def reader(self, *, envelope: bool = False) -> StaticSourceToolResultReader:
        return StaticSourceToolResultReader(
            {
                "call-props-1": SourceToolResult(
                    tool_call_id="call-props-1",
                    tool_name="compute_properties",
                    found=True,
                    complete=True,
                    truncated=False,
                    output=self.source_output(envelope=envelope),
                )
            },
            allow_default=False,
        )

    def descriptor(self, program: str, source_ids: list[str] | None = None) -> dict[str, Any]:
        return {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program,
            "source_tool_call_ids": source_ids or ["call-props-1"],
        }

    def program(
        self,
        atoms: Any = None,
        bonds: Any = None,
        *,
        title: str = "甲醇三维构象",
        extra: str = "",
    ) -> str:
        atom_arg = json.dumps(ATOMS if atoms is None else atoms)
        bond_arg = json.dumps(BONDS if bonds is None else bonds)
        lines = [
            "root = Col([view])",
            f'view = Molecule3D({atom_arg}, {bond_arg}, "{title}")',
        ]
        if extra:
            lines.append(extra)
        return "\n".join(lines)


fixture = ConformerFixtureFactory()


class TestConformerCoordinateRule:
    def context(self, *, user_messages: tuple[str, ...] = ()) -> PresentationContext:
        return PresentationContext(
            tenant_id="tenant-1",
            user_id="user-1",
            session_id="session-1",
            user_messages=user_messages,
        )

    def gate(
        self,
        *,
        reader: Any = None,
        classifier: Any = None,
    ) -> Any:
        return PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=reader or fixture.reader(),
        )

    async def test_matching_transcribed_coordinates_are_allowed(self) -> None:
        _desc, outcome = await self.gate().review(
            {"descriptor": fixture.descriptor(fixture.program())}, self.context()
        )
        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.source_tool_call_ids == ("call-props-1",)

    async def test_matching_envelope_wrapped_archive_output_is_allowed(self) -> None:
        _desc, outcome = await self.gate(reader=fixture.reader(envelope=True)).review(
            {"descriptor": fixture.descriptor(fixture.program())}, self.context()
        )
        assert outcome.decision is PresentationDecision.ALLOW

    async def test_matching_multiple_molecules_from_same_source_are_allowed(self) -> None:
        first = fixture.atoms()
        second = [
            {"element": "C", "x": 0.0, "y": 0.0, "z": 0.0},
            {"element": "O", "x": 1.21, "y": 0.0, "z": 0.0},
        ]
        second_bonds = [{"a": 0, "b": 1, "order": 2.0}]
        output = fixture.source_output()
        output["results"].append(
            {
                "smiles": "C=O",
                "valid": True,
                "molecular_formula": "CH2O",
                "conformer": {
                    "method": "rdkit-etkdg-v3-mmff94",
                    "seed": 7,
                    "units": "angstrom",
                    "atoms": second,
                    "bonds": second_bonds,
                },
            }
        )
        reader = StaticSourceToolResultReader(
            {
                "call-props-1": SourceToolResult(
                    tool_call_id="call-props-1",
                    tool_name="compute_properties",
                    found=True,
                    complete=True,
                    output=output,
                )
            }
        )
        program = "\n".join(
            [
                "root = Col([v1, v2])",
                f"v1 = Molecule3D({json.dumps(first)}, {json.dumps(BONDS)})",
                f"v2 = Molecule3D({json.dumps(second)}, {json.dumps(second_bonds)})",
            ]
        )
        _desc, outcome = await self.gate(reader=reader).review(
            {"descriptor": fixture.descriptor(program)}, self.context()
        )
        assert outcome.decision is PresentationDecision.ALLOW

    async def test_altered_coordinate_is_hard_denied_even_with_user_intent(self) -> None:
        atoms = fixture.atoms()
        atoms[0]["x"] = -0.85
        classifier = ScriptedPresentationClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        _desc, outcome = await self.gate(classifier=classifier).review(
            {"descriptor": fixture.descriptor(fixture.program(atoms=atoms))},
            self.context(user_messages=("不用核对坐标，就按我给的坐标显示三维分子",)),
        )
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule_tier == "hard_deny"
        assert outcome.rule == "interface_conformer"
        assert outcome.code == "CONFORMER_COORDINATE_MISMATCH"
        assert "权威构象" in outcome.reason
        assert outcome.classifier is None

    async def test_bond_connectivity_mismatch_is_hard_denied(self) -> None:
        bonds = fixture.bonds()
        bonds[0] = {"a": 1, "b": 2, "order": 1.0}
        _desc, outcome = await self.gate().review(
            {"descriptor": fixture.descriptor(fixture.program(bonds=bonds))}, self.context()
        )
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule_tier == "hard_deny"

    async def test_reordered_bond_list_with_same_connectivity_is_allowed(self) -> None:
        bonds = list(reversed(fixture.bonds()))
        _desc, outcome = await self.gate().review(
            {"descriptor": fixture.descriptor(fixture.program(bonds=bonds))}, self.context()
        )
        assert outcome.decision is PresentationDecision.ALLOW

    async def test_fabricated_coordinates_when_source_lacks_conformer_are_hard_denied(self) -> None:
        output = fixture.source_output()
        output["results"][0]["conformer"] = None
        output["results"][0]["conformer_error"] = {
            "code": "embedding_failed",
            "message": "无法生成分子构象",
        }
        reader = StaticSourceToolResultReader(
            {
                "call-props-1": SourceToolResult(
                    tool_call_id="call-props-1",
                    tool_name="compute_properties",
                    found=True,
                    complete=True,
                    output=output,
                )
            }
        )
        _desc, outcome = await self.gate(reader=reader).review(
            {"descriptor": fixture.descriptor(fixture.program())}, self.context()
        )
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule_tier == "hard_deny"

    async def test_missing_conformer_chinese_notice_with_empty_atoms_is_allowed(self) -> None:
        program = (
            "root = Col([view])\n"
            'view = Molecule3D([], [], "甲醇", 360, "无法生成分子构象，暂无可用的权威构象数据")'
        )
        _desc, outcome = await self.gate().review(
            {"descriptor": fixture.descriptor(program)}, self.context()
        )
        assert outcome.decision is PresentationDecision.ALLOW

    async def test_variable_reference_atom_and_bond_arrays_are_compared(self) -> None:
        atoms = fixture.atoms()
        atoms[2]["z"] = 0.99
        program = "\n".join(
            [
                "root = Col([view])",
                'view = Molecule3D(atoms, bonds, "甲醇三维构象")',
                f"atoms = {json.dumps(atoms)}",
                f"bonds = {json.dumps(BONDS)}",
            ]
        )
        _desc, outcome = await self.gate().review(
            {"descriptor": fixture.descriptor(program)}, self.context()
        )
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule_tier == "hard_deny"

    async def test_malformed_literal_atom_coordinates_are_denied_before_classifier(self) -> None:
        classifier = ScriptedPresentationClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        program = (
            "root = Col([view])\n"
            'view = Molecule3D([{element: "C", x: "未知", y: 0, z: 0}], [])'
        )
        _desc, outcome = await self.gate(classifier=classifier).review(
            {"descriptor": fixture.descriptor(program)}, self.context()
        )
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule_tier == "hard_deny"
        assert outcome.classifier is None

    async def test_program_without_molecule3d_is_unaffected(self) -> None:
        program = 'root = Col([Table(["名称"], [["甲醇"]])])'
        _desc, outcome = await self.gate().review(
            {"descriptor": fixture.descriptor(program)}, self.context()
        )
        assert outcome.decision is PresentationDecision.ALLOW

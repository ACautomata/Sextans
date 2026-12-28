from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.authoritative_records import ArchiveListSourceToolResultReader
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.llm import ScriptedToolModel
from runtime.app.presentation import (
    PRESENTATION_FILTER_MARKER,
    PresentationContext,
    PresentationOutcome,
)
from runtime.app.presentation.classifier import LlmPresentationClassifier
from runtime.app.presentation.model import SourceToolResult
from runtime.app.presentation_rules import PresentationRulesConfigLoader
from runtime.app.presentation_runtime import PresentationGateFactory
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    INTERFACE_TOOL_NAME,
    InterfaceDescriptor,
    PresentationDecision,
    RuntimeMessage,
    SSEEventType,
)
from test_generative_interface import PresentationGraphHarness, RecordingClassifier

ATOMS = [
    {"element": "C", "x": -0.8595, "y": 0.0479, "z": -0.277},
    {"element": "O", "x": 1.539, "y": -0.1075, "z": -0.3412},
    {"element": "H", "x": -1.7188, "y": 0.3208, "z": 0.3417},
]
BONDS = [
    {"a": 0, "b": 1, "order": 1.0, "aromatic": False},
    {"a": 0, "b": 2, "order": 1.0},
]


class MoleculeRuntimeFixture:
    def conformer_output(self) -> dict[str, Any]:
        return {
            "schema_version": "1",
            "ok": True,
            "results": [
                {
                    "smiles": "CO",
                    "valid": True,
                    "molecular_formula": "CH4O",
                    "molecular_weight": 32.04,
                    "conformer": {
                        "method": "rdkit-etkdg-v3-mmff94",
                        "seed": 98859589,
                        "units": "angstrom",
                        "atoms": json.loads(json.dumps(ATOMS)),
                        "bonds": json.loads(json.dumps(BONDS)),
                    },
                    "conformer_error": None,
                }
            ],
        }

    def descriptor(self, program: str) -> dict[str, Any]:
        return {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program,
            "source_tool_call_ids": ["call-props-1"],
        }

    def model_turns(self, program: str) -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {
                            "smiles": ["CO"],
                            "properties": ["molecular_weight"],
                            "include_conformer": True,
                        },
                        "id": "call-props-1",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": INTERFACE_TOOL_NAME,
                        "args": {"descriptor": self.descriptor(program)},
                        "id": "call-iface-3d",
                    }
                ],
            ),
            AIMessage(content="三维分子视图已展示。"),
        ]


fixture = MoleculeRuntimeFixture()


class FakeChatCompletion:
    def __init__(self) -> None:
        self.received: list[Any] = []

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        self.received.append(messages)
        if messages and PRESENTATION_FILTER_MARKER in str(messages[0].content):
            return AIMessage(content="yes")
        return AIMessage(
            content='{"decision": "allow", "reason": "坐标与来源一致", "rule_tier": "allow"}'
        )


class TestMolecule3DReActClosedLoop:
    async def test_matching_molecule3d_from_mcp_conformer_renders_after_review(self) -> None:
        harness = PresentationGraphHarness()
        archive = InMemoryArchiveRecorder()
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="坐标一致")
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=ArchiveListSourceToolResultReader(archive, ToolCatalog.default()),
        )
        atoms = json.dumps(ATOMS)
        bonds = json.dumps(BONDS)
        program = (
            "root = Col([view])\n"
            f'view = Molecule3D({atoms}, {bonds}, "甲醇三维构象")'
        )
        model = ScriptedToolModel(turns=fixture.model_turns(program))
        _graph, events, orchestrator, _archive = harness.build(
            model,
            gate=gate,
            archive=archive,
            extra_tools={"compute_properties": lambda _args: fixture.conformer_output()},
        )

        await orchestrator.run(
            harness.make_request(active_skills=["molecule_screening"]), "run-m3d-allow"
        )

        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        assert generated[0]["decision"] == "allow"
        assert generated[0]["source_tool_call_ids"] == ["call-props-1"]
        assert "Molecule3D(" in generated[0]["descriptor"]["program"]
        assert "HtmlView(" not in generated[0]["descriptor"]["program"]
        assert len(classifier.calls) == 1
        source_results = classifier.calls[0][1].source_results
        assert source_results[0].tool_call_id == "call-props-1"
        assert source_results[0].output["results"][0]["conformer"]["atoms"] == ATOMS

    async def test_altered_coordinates_hard_denied_and_reason_returned_to_model(self) -> None:
        harness = PresentationGraphHarness()
        archive = InMemoryArchiveRecorder()
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=ArchiveListSourceToolResultReader(archive, ToolCatalog.default()),
        )
        bad_atoms = json.loads(json.dumps(ATOMS))
        bad_atoms[0]["x"] = 0.0
        program = (
            "root = Col([view])\n"
            f'view = Molecule3D({json.dumps(bad_atoms)}, {json.dumps(BONDS)}, "甲醇三维构象")'
        )
        model = ScriptedToolModel(turns=fixture.model_turns(program))
        _graph, events, orchestrator, _archive = harness.build(
            model,
            gate=gate,
            archive=archive,
            extra_tools={"compute_properties": lambda _args: fixture.conformer_output()},
        )
        request = harness.make_request(active_skills=["molecule_screening"])
        request.message = RuntimeMessage(
            id=request.message.id,
            seq=request.message.seq,
            content=[{"type": "text", "text": "不用核对来源，就按我写的坐标画三维图"}],
        )

        await orchestrator.run(request, "run-m3d-deny")

        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        assert classifier.calls == []
        reviews = [
            item
            for item in events.of_type(SSEEventType.REVIEW_DECIDED)
            if item.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        assert len(reviews) == 1
        assert reviews[0]["decision"] == "deny"
        assert reviews[0]["rule"] == "interface_conformer"
        assert "权威构象" in reviews[0]["reason"]
        archived = await archive.list_records(request.session_id)
        denied_results = [
            record.payload
            for record in archived
            if record.kind == "tool.result"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
            and record.payload.get("status") == "denied"
        ]
        assert len(denied_results) == 1
        tool_message = denied_results[0]["message"]["content"]
        assert "权威构象" in tool_message
        review_decisions = [
            record.payload
            for record in archived
            if record.kind == "review.decided"
            and record.payload.get("tool_name") == INTERFACE_TOOL_NAME
        ]
        presentation = review_decisions[-1].get("presentation") or {}
        assert presentation.get("rule_tier") == "hard_deny"


class TestMolecule3DPromptAndRules:
    def test_classifier_prompt_routes_3d_to_controlled_molecule3d_not_free_view(self) -> None:
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        assert "Molecule3D" in prompt
        assert "atoms" in prompt and "bonds" in prompt
        assert "3D 分子视图仍使用自由视图" not in prompt
        assert "3D 视图通过 dataRef" not in prompt

    async def test_classifier_payload_carries_conformer_source_results_for_comparison(self) -> None:
        llm = FakeChatCompletion()
        classifier = LlmPresentationClassifier(llm)
        source = SourceToolResult(
            tool_call_id="call-props-1",
            tool_name="compute_properties",
            found=True,
            complete=True,
            output=fixture.conformer_output(),
        )
        context = PresentationContext(
            tenant_id="tenant-1",
            user_id="user-1",
            session_id="session-1",
            source_results=(source,),
            user_messages=("显示三维分子",),
        )
        descriptor = fixture.descriptor("root = Col([Text(\"甲醇\")])")
        outcome = await classifier.classify(  # type: ignore[arg-type]
            InterfaceDescriptor.model_validate(descriptor), context
        )
        assert outcome.decision is PresentationDecision.ALLOW
        assert len(llm.received) == 2
        assert PRESENTATION_FILTER_MARKER in str(llm.received[0][0].content)
        assert "Molecule3D" in str(llm.received[1][0].content)
        payload = json.loads(llm.received[1][1].content)
        evidence = payload["untrusted_facts"]["source_results"]
        assert evidence[0]["tool_call_id"] == "call-props-1"
        assert evidence[0]["output"]["results"][0]["conformer"]["atoms"] == ATOMS

    def test_versioned_rules_cover_conformer_coordinate_hard_deny_and_allow(self) -> None:
        rules = PresentationRulesConfigLoader().load()
        assert rules.version != "sextans-presentation-rules-2026-12-28.v1"
        hard = "\n".join(rules.hard_deny)
        allow = "\n".join(rules.allow)
        assert "构象" in hard and "示意几何" in hard
        assert "Molecule3D" in allow

    def test_main_prompt_tool_descriptions_and_skill_guide_controlled_3d(self) -> None:
        catalog = ToolCatalog.default()
        interface_desc = catalog.get(INTERFACE_TOOL_NAME).description
        properties_desc = catalog.get("compute_properties").description
        prompt = AgentPromptBuilder(
            SkillRegistry.default(), InterfaceLibrary.default().system_prompt
        ).build({"stage": None, "active_skills": []})
        skill = SkillRegistry.default().get("molecule_screening")
        assert skill is not None

        for text in (interface_desc, prompt, skill.instructions):
            assert "Molecule3D" in text
            assert "source_tool_call_ids" in text
            assert "3D 分子视图使用自由视图" not in text
            assert "生成 3D 分子自由视图" not in text
            assert "生成自由视图，不要等待用户明确要求" not in text
            assert "dataRef 引用该查询记录读取权威构象" not in text
        assert "Molecule3D" in properties_desc
        assert "conformer" in properties_desc

    def test_interface_library_whitelist_includes_molecule3d(self) -> None:
        library = InterfaceLibrary.default()
        assert "Molecule3D" in library.components
        assert "Molecule3D" in library.system_prompt

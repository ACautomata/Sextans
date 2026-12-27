from __future__ import annotations

import json
from pathlib import Path

import pytest
from sextans.contracts import (
    SCHEMA_VERSION,
    HandoffConfirmedEvent,
    HandoffDocument,
    HandoffDraft,
    HandoffPayloadValidator,
    HandoffStatus,
    MoleculeFormulationPayload,
    SchemaExporter,
    StageChain,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestHandoffContracts:
    def test_stage_chain_is_forward_only_and_capped_at_depth_three(self) -> None:
        assert StageChain.next_stage("molecule") == "formulation"
        assert StageChain.next_stage("formulation") == "material"
        assert StageChain.next_stage("material") is None
        assert StageChain.can_handoff("molecule", 0)
        assert StageChain.can_handoff("formulation", 1)
        assert not StageChain.can_handoff("material", 2)
        assert not StageChain.can_handoff("formulation", 2)
        assert not StageChain.can_handoff("formulation", 3)
        with pytest.raises(ValueError):
            StageChain.validate_transition("formulation", "molecule", 1)
        with pytest.raises(ValueError):
            StageChain.validate_transition("molecule", "formulation", 2)

    def test_molecule_to_formulation_payload_is_typed(self) -> None:
        payload = HandoffPayloadValidator.validate(
            "molecule",
            "formulation",
            {
                "candidates": [
                    {
                        "molecule_id": "M-001",
                        "smiles": "O=S1(=O)CCCO1",
                        "name": "1,3-丙烷磺酸内酯",
                        "properties": {"homo_ev": -7.1, "lumo_ev": 1.2},
                        "rank": 1,
                        "rationale": "成膜性能好",
                    }
                ],
                "criteria": {"weights": {"homo_ev": -1.0}},
                "evidence_refs": ["P-1"],
            },
        )
        parsed = MoleculeFormulationPayload.model_validate(payload)
        assert parsed.candidates[0].molecule_id == "M-001"
        assert parsed.candidates[0].properties["homo_ev"] == -7.1
        with pytest.raises(ValueError):
            HandoffPayloadValidator.validate("molecule", "formulation", {"candidates": "bad"})

    def test_formulation_to_material_payload_is_typed(self) -> None:
        payload = HandoffPayloadValidator.validate(
            "formulation",
            "material",
            {
                "formulation": {
                    "components": [
                        {"name": "LiPF6", "role": "锂盐", "ratio": 13},
                        {"name": "EC", "role": "溶剂", "ratio": 30},
                    ],
                    "process_params": {"temperature_c": 60},
                },
                "validation_report": {"passed": True},
                "evidence_refs": ["P-2"],
            },
        )
        assert payload["formulation"]["components"][0]["name"] == "LiPF6"
        with pytest.raises(ValueError):
            HandoffPayloadValidator.validate("formulation", "material", {"formulation": 1})

    def test_handoff_document_and_event_contracts(self) -> None:
        document = HandoffDocument(
            handoff_id="h1",
            from_session_id="s1",
            from_stage="molecule",
            to_stage="formulation",
            prompt="基于候选分子筛选配方",
            payload={"candidates": []},
            artifact_refs=["a1"],
            suggested_skills=["formulation_screening"],
            status=HandoffStatus.DRAFT,
        )
        dumped = json.loads(document.model_dump_json())
        assert dumped["schema_version"] == SCHEMA_VERSION
        assert dumped["status"] == "draft"
        assert dumped["to_session_id"] is None
        event = HandoffConfirmedEvent(
            handoff_id="h1",
            from_session_id="s1",
            to_session_id="s2",
            tenant_id="t1",
            user_id="u1",
            stage="formulation",
            prompt="基于候选分子筛选配方",
        )
        assert event.stage == "formulation"
        draft = HandoffDraft(from_stage="molecule", to_stage="formulation", prompt="x")
        assert draft.payload == {}

    def test_handoff_schema_snapshots_match(self) -> None:
        exported = SchemaExporter.export()
        for filename in (
            "handoff_document.schema.json",
            "handoff_draft.schema.json",
            "handoff_draft_request.schema.json",
            "handoff_confirmed_event.schema.json",
            "molecule_formulation_payload.schema.json",
            "formulation_material_payload.schema.json",
        ):
            assert filename in exported
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot, f"{filename} drifted; run `make schemas`"

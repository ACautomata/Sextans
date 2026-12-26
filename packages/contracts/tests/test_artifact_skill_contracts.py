from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    ArtifactCreatedData,
    ArtifactType,
    SchemaExporter,
    SkillActivationData,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestArtifactSkillContracts:
    def test_artifact_created_event_data_shape(self) -> None:
        data = ArtifactCreatedData(
            tenant_id="t1",
            artifact_id="0190f000-0000-7000-8000-0000000000aa",
            artifact_type=ArtifactType.MOLECULE_CANDIDATES,
            title="候选分子（2 个）",
            summary="按 HOMO 能级排序",
            payload={"candidates": [{"molecule_id": "M-001"}]},
            refs=["0190f000-0000-7000-8000-0000000000aa"],
            tool_call_id="call-1",
        )
        dumped = json.loads(data.model_dump_json())
        assert dumped["artifact_type"] == "molecule_candidates"
        assert dumped["refs"] == ["0190f000-0000-7000-8000-0000000000aa"]
        assert dumped["schema_version"] == SCHEMA_VERSION
        with pytest.raises(ValidationError):
            ArtifactCreatedData(
                tenant_id="t1",
                artifact_id="a1",
                artifact_type="unknown_kind",
                title="x",
                summary="y",
            )

    def test_skill_activation_event_data_shape(self) -> None:
        data = SkillActivationData(
            tenant_id="t1",
            skill_id="molecule_screening",
            name="分子筛查",
            action="activated",
            active_skills=["molecule_screening", "literature_search"],
        )
        dumped = json.loads(data.model_dump_json())
        assert dumped["action"] == "activated"
        assert dumped["name"] == "分子筛查"
        with pytest.raises(ValidationError):
            SkillActivationData(
                tenant_id="t1", skill_id="x", name="x", action="paused", active_skills=[]
            )

    def test_artifact_and_skill_event_schema_snapshots_match(self) -> None:
        exported = SchemaExporter.export()
        for filename in ("artifact_created_data.schema.json", "skill_activation_data.schema.json"):
            assert filename in exported, f"{filename} missing from SchemaExporter"
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot, f"{filename} drifted; run `make schemas`"

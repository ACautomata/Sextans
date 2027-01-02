from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    CreateTeamTaskInput,
    SchemaExporter,
    TeamTaskView,
    UpdateTeamTaskInput,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"
TEAM_TASK_SCHEMAS = (
    "create_team_task_input.schema.json",
    "team_task.schema.json",
    "team_board.schema.json",
)


class TestTeamTaskContractWithoutNumericalFlag:
    def test_create_and_view_carry_no_numerical_requirement_flag(self) -> None:
        create = CreateTeamTaskInput(
            title="优化吸附自由能",
            assignee_actor_id="main",
            idempotency_key="key-1",
        )
        assert "requires_numerical" not in CreateTeamTaskInput.model_fields
        assert "requires_numerical" not in create.model_dump(mode="json")
        with pytest.raises(ValidationError):
            CreateTeamTaskInput(
                title="优化吸附自由能",
                assignee_actor_id="main",
                idempotency_key="key-2",
                requires_numerical=True,
            )

        now = "2026-12-29T00:00:00+00:00"
        view = TeamTaskView(
            id=uuid4(),
            research_task_id=uuid4(),
            title="优化吸附自由能",
            detail="",
            creator_actor_id="main",
            assignee_actor_id="main",
            status="pending",
            version=1,
            created_at=now,
            updated_at=now,
        )
        assert "requires_numerical" not in TeamTaskView.model_fields
        assert "requires_numerical" not in view.model_dump(mode="json")
        round_trip = TeamTaskView.model_validate(view.model_dump(mode="json"))
        assert "requires_numerical" not in round_trip.model_dump(mode="json")

    def test_update_input_forbids_requires_numerical(self) -> None:
        base = {
            "expected_version": 1,
            "status": "completed",
            "record_refs": ["raw:11111111-1111-7111-8111-111111111111"],
        }
        assert "requires_numerical" not in UpdateTeamTaskInput.model_fields
        with pytest.raises(ValidationError):
            UpdateTeamTaskInput.model_validate({**base, "requires_numerical": False})

    def test_collaboration_schema_snapshots_drop_requires_numerical(self) -> None:
        exported = SchemaExporter.export()
        for filename in TEAM_TASK_SCHEMAS:
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot
            assert "requires_numerical" not in json.dumps(snapshot)

        create_schema = CreateTeamTaskInput.model_json_schema()
        assert "requires_numerical" not in create_schema["properties"]
        assert "requires_numerical" not in create_schema.get("required", [])
        update_schema = UpdateTeamTaskInput.model_json_schema()
        assert "requires_numerical" not in update_schema["properties"]

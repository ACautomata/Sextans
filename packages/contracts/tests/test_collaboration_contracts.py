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


class TestTeamTaskNumericalContract:
    def test_create_and_view_support_requires_numerical_default_false(self) -> None:
        create = CreateTeamTaskInput(
            title="优化数值模型",
            assignee_actor_id="main",
            idempotency_key="key-1",
        )
        assert create.requires_numerical is False
        numerical = CreateTeamTaskInput(
            title="优化数值模型",
            assignee_actor_id="main",
            idempotency_key="key-2",
            requires_numerical=True,
        )
        assert numerical.requires_numerical is True

        now = "2026-12-29T00:00:00+00:00"
        view = TeamTaskView(
            id=uuid4(),
            research_task_id=uuid4(),
            title="优化数值模型",
            detail="",
            creator_actor_id="main",
            assignee_actor_id="main",
            status="pending",
            version=1,
            requires_numerical=True,
            created_at=now,
            updated_at=now,
        )
        assert view.requires_numerical is True
        assert TeamTaskView.model_validate(view.model_dump(mode="json")).requires_numerical is True

    def test_update_input_forbids_requires_numerical(self) -> None:
        base = {
            "expected_version": 1,
            "status": "completed",
            "record_refs": ["tc-1"],
        }
        assert "requires_numerical" not in UpdateTeamTaskInput.model_fields
        with pytest.raises(ValidationError):
            UpdateTeamTaskInput.model_validate({**base, "requires_numerical": False})

    def test_collaboration_schema_snapshots_carry_requires_numerical(self) -> None:
        exported = SchemaExporter.export()
        for filename in (
            "create_team_task_input.schema.json",
            "team_task.schema.json",
            "team_board.schema.json",
        ):
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot

        create_schema = CreateTeamTaskInput.model_json_schema()
        assert "requires_numerical" not in create_schema["required"]
        assert create_schema["properties"]["requires_numerical"] == {
            "default": False,
            "type": "boolean",
            "title": "Requires Numerical",
        }
        update_schema = UpdateTeamTaskInput.model_json_schema()
        assert "requires_numerical" not in update_schema["properties"]

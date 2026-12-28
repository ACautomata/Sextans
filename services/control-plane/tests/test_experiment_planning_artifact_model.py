from __future__ import annotations

import contextlib
import io
import logging
import warnings
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.web.schemas import ArtifactSerializer
from application.artifact.model import ARTIFACT_TYPES, Artifact, InvalidArtifactInput
from drf_spectacular.generators import SchemaGenerator


class TestExperimentPlanningArtifactModel:
    def valid_payload(self) -> dict:
        return {
            "goal": "优化目标催化自由能",
            "model_rationale": "基于显式位点吸附模型与定稿脚本求解。",
            "parameters": {"temperature_k": 298.15},
            "quoted_metrics": [
                {
                    "name": "吸附自由能",
                    "metric_key": "ads_gibbs",
                    "value": 4.21,
                    "unit": "eV",
                    "run_id": "run-1",
                    "tool_call_id": "tc-1",
                }
            ],
            "run_refs": [
                {
                    "tool_call_id": "tc-1",
                    "run_id": "run-1",
                    "purpose": "提供正式求解自由能",
                }
            ],
            "objective_constraints": [],
            "sections": [],
        }

    def create_report(self, payload: dict) -> Artifact:
        return Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type="experiment_planning_report",
            title="实验规划报告",
            summary="摘要",
            payload=payload,
            now=datetime.now(UTC),
        )

    def test_artifact_types_and_serializer_expose_fifth_type(self) -> None:
        assert ARTIFACT_TYPES == (
            "molecule_candidates",
            "formulation_candidates",
            "evidence_list",
            "experiment_plan",
            "experiment_planning_report",
        )
        field = ArtifactSerializer().fields["artifact_type"]
        choices = (
            set(field.choices.keys())
            if isinstance(field.choices, dict)
            else set(field.choices)
        )
        assert choices == set(ARTIFACT_TYPES)

    def test_openapi_artifact_type_enum_contains_planning_report(self) -> None:
        logging.getLogger("drf_spectacular").setLevel(logging.ERROR)
        with warnings.catch_warnings(), contextlib.redirect_stderr(io.StringIO()):
            warnings.simplefilter("ignore")
            schema = SchemaGenerator().get_schema(public=True)
        enum_values = schema["components"]["schemas"]["ArtifactTypeEnum"]["enum"]
        assert enum_values == [
            "molecule_candidates",
            "formulation_candidates",
            "evidence_list",
            "experiment_plan",
            "experiment_planning_report",
        ]

    def test_report_artifact_confirm_uses_shared_payload_rules(self) -> None:
        artifact = self.create_report(self.valid_payload())
        confirmed = artifact.decide("confirm", None, datetime.now(UTC))
        assert confirmed.status == "approved"

        invalid = self.valid_payload()
        invalid["quoted_metrics"][0]["value"] = float("inf")
        bad_artifact = self.create_report(invalid)
        with pytest.raises(InvalidArtifactInput) as captured:
            bad_artifact.decide("confirm", None, datetime.now(UTC))
        assert captured.value.violations

from __future__ import annotations

from uuid import uuid4

import pytest
from application.artifact.model import InvalidArtifactInput
from application.artifact.validation import AuthoritativeArtifactValidation
from sextans_contracts import ArtifactCard, ArtifactType, ValidationReport, ValidationScope


def report(artifact_id, validation_id) -> ValidationReport:
    return ValidationReport(
        validation_id=str(validation_id),
        artifact_id=str(artifact_id),
        domain="formulation_candidates",
        status="passed",
        scope=ValidationScope(domain="配方"),
        input={"components": [{"name": "碳酸乙烯酯", "ratio": 1.0}]},
        input_hash="sha256:" + "a" * 64,
        rule_set_version="rules-v1",
        implementation_version="impl-v1",
    )


class Reports:
    def __init__(self, value):
        self.value = value

    def fetch(self, tenant_id, validation_id, domain):
        return self.value


def test_control_plane_requires_authoritative_report_matching_exact_card() -> None:
    artifact_id, validation_id = uuid4(), uuid4()
    original = report(artifact_id, validation_id)
    card = ArtifactCard(
        artifact_id=artifact_id,
        artifact_type=ArtifactType.FORMULATION_CANDIDATES,
        title="候选配方",
        summary="通过当前编码规则",
        payload={"candidates": []},
        validation=original,
        validation_state="verified",
    )
    gate = AuthoritativeArtifactValidation(Reports(original))
    assert gate.verify(uuid4(), "formulation_candidates", card).payload == {"candidates": []}
    forged = card.model_copy(update={"validation": original.model_copy(update={"passed": True})})
    other = AuthoritativeArtifactValidation(Reports(None))
    with pytest.raises(InvalidArtifactInput):
        other.verify(uuid4(), "formulation_candidates", forged)
    modified = card.model_copy(update={"validation": original.model_copy(update={"input_hash": "sha256:" + "b" * 64})})
    with pytest.raises(InvalidArtifactInput):
        gate.verify(uuid4(), "formulation_candidates", modified)
    with pytest.raises(InvalidArtifactInput):
        gate.verify(uuid4(), "formulation_candidates", card.model_copy(update={"validation": None}))


def test_editing_verified_artifact_cannot_keep_stale_pass_report() -> None:
    from datetime import UTC, datetime

    from application.artifact.model import Artifact

    artifact_id, validation_id = uuid4(), uuid4()
    artifact = Artifact.create(
        tenant_id=uuid4(), session_id=uuid4(), artifact_type="formulation_candidates",
        title="候选配方", summary="通过当前编码规则", payload={},
        artifact_id=artifact_id, now=datetime.now(UTC),
        validation_state="verified",
        validation_report=report(artifact_id, validation_id).model_dump(mode="json"),
    )
    with pytest.raises(InvalidArtifactInput):
        artifact.decide("edit", {"candidates": []}, datetime.now(UTC))
    confirmed = artifact.decide("confirm", None, datetime.now(UTC))
    assert confirmed.status == "approved"
    assert confirmed.validation_state == "verified"

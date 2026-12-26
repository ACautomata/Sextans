from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from adapter.web.serializers import ApiSerializer
from application.artifact.model import Artifact, InvalidArtifactInput
from application.artifact.validation import AuthoritativeArtifactValidation
from memory.application.index.model import MemoryIndexDraft, RawRecordReference
from sextans.contracts import ArtifactCard, ArtifactType, ValidationReport


class Reports:
    def __init__(self, value):
        self.value = value

    def fetch(self, tenant_id, validation_id, domain):
        if isinstance(self.value, ArtifactCard):
            return self.value
        if self.value is None:
            return None
        return ArtifactCard(
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            artifact_id=UUID(self.value.artifact_id) if self.value.artifact_id else None,
            title="候选配方" if self.value.passed else f"探索记录：{self.value.status}",
            summary="通过当前编码规则" if self.value.passed else "仅供修正，不是已核验候选",
            payload=self.value.input,
            validation=self.value,
            validation_state=self.value.artifact_state,
        )


class TestDomainValidationGate:
    def report(self, artifact_id, validation_id, **updates) -> ValidationReport:
        return ValidationReport.model_validate(
            {
                "validation_id": str(validation_id),
                "artifact_id": str(artifact_id) if artifact_id else None,
                "domain": "formulation_candidates",
                "status": "passed",
                "scope": {"domain": "配方"},
                "input": {"components": [{"name": "碳酸乙烯酯", "ratio": 1.0}]},
                "input_hash": "sha256:" + "a" * 64,
                "artifact_payload_hash": "sha256:" + "c" * 64,
                "rule_set_version": "rules-v1",
                "implementation_version": "impl-v1",
                **updates,
            }
        )

    def test_control_plane_requires_authoritative_report_matching_exact_card(self) -> None:
        artifact_id, validation_id = uuid4(), uuid4()
        original = self.report(artifact_id, validation_id)
        card = ArtifactCard(
            artifact_id=artifact_id,
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            title="候选配方",
            summary="通过当前编码规则",
            payload={"candidates": []},
            validation=original,
            validation_state="verified",
        )
        original = original.model_copy(
            update={"artifact_payload_hash": ValidationReport.canonical_hash(card.payload)}
        )
        card = card.model_copy(update={"validation": original})
        gate = AuthoritativeArtifactValidation(Reports(card))
        assert gate.verify(uuid4(), "formulation_candidates", card).payload == {"candidates": []}
        forged = card.model_copy(
            update={"validation": original.model_copy(update={"passed": True})}
        )
        other = AuthoritativeArtifactValidation(Reports(None))
        with pytest.raises(InvalidArtifactInput):
            other.verify(uuid4(), "formulation_candidates", forged)
        modified = card.model_copy(
            update={"validation": original.model_copy(update={"input_hash": "sha256:" + "b" * 64})}
        )
        with pytest.raises(InvalidArtifactInput):
            gate.verify(uuid4(), "formulation_candidates", modified)
        with pytest.raises(InvalidArtifactInput):
            gate.verify(
                uuid4(), "formulation_candidates", card.model_copy(update={"validation": None})
            )

    def test_editing_verified_artifact_cannot_keep_stale_pass_report(self) -> None:

        artifact_id, validation_id = uuid4(), uuid4()
        artifact = Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type="formulation_candidates",
            title="候选配方",
            summary="通过当前编码规则",
            payload={},
            artifact_id=artifact_id,
            now=datetime.now(UTC),
            validation_state="verified",
            validation_report=self.report(artifact_id, validation_id).model_dump(mode="json"),
        )
        with pytest.raises(InvalidArtifactInput):
            artifact.decide("edit", {"candidates": []}, datetime.now(UTC))
        confirmed = artifact.decide("confirm", None, datetime.now(UTC))
        assert confirmed.status == "approved"
        assert confirmed.validation_state == "verified"

    def test_authoritative_gate_rejects_payload_edited_after_publication(self) -> None:
        artifact_id, validation_id = uuid4(), uuid4()
        original = self.report(artifact_id, validation_id)
        card = ArtifactCard(
            artifact_id=artifact_id,
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            title="候选配方",
            summary="通过当前编码规则",
            payload=original.input,
            validation=original,
            validation_state="verified",
        )
        original = original.model_copy(
            update={"artifact_payload_hash": ValidationReport.canonical_hash(card.payload)}
        )
        card = card.model_copy(update={"validation": original})
        gate = AuthoritativeArtifactValidation(Reports(card))
        tampered = card.model_copy(
            update={"payload": {"components": [{"name": "禁用组分", "ratio": 1.0}]}}
        )
        with pytest.raises(InvalidArtifactInput, match="原始卡片"):
            gate.verify(uuid4(), "formulation_candidates", tampered)

    def test_failed_and_indeterminate_explorations_are_not_verified_or_confirmable(self) -> None:

        for status in ("failed", "indeterminate"):
            original = self.report(
                None,
                uuid4(),
                status=status,
                passed=False,
                artifact_payload_hash=None,
            )
            card = ArtifactCard(
                artifact_type=ArtifactType.FORMULATION_CANDIDATES,
                title=f"探索记录：{status}",
                summary="仅供修正，不是已核验候选",
                payload=original.input,
                validation=original,
                validation_state=status,
            )
            gate = AuthoritativeArtifactValidation(Reports(card))
            outcome = gate.verify(uuid4(), "formulation_candidates", card)
            assert outcome.report.status == status
            recorded = card.model_copy(update={"artifact_id": uuid4()})
            outcome = gate.verify(uuid4(), "formulation_candidates", recorded)
            artifact = Artifact.create(
                tenant_id=uuid4(),
                session_id=uuid4(),
                artifact_type="formulation_candidates",
                artifact_id=recorded.artifact_id,
                title=card.title,
                summary=card.summary,
                payload=card.payload,
                now=datetime.now(UTC),
                validation_state=outcome.report.artifact_state,
                validation_report=outcome.report.model_dump(mode="json"),
            )
            with pytest.raises(InvalidArtifactInput, match="探索"):
                artifact.decide("confirm", None, datetime.now(UTC))

    def test_public_artifact_response_exposes_complete_validation_report(self) -> None:

        record_id = uuid4()
        original = self.report(
            None,
            uuid4(),
            status="indeterminate",
            passed=False,
            artifact_payload_hash=None,
        )
        artifact = Artifact.create(
            tenant_id=uuid4(),
            session_id=uuid4(),
            artifact_type="formulation_candidates",
            artifact_id=record_id,
            title="探索记录：indeterminate",
            summary="仅供修正，不是已核验候选",
            payload=original.input,
            validation_state="indeterminate",
            validation_report=original.model_dump(mode="json"),
            now=datetime.now(UTC),
        )
        response = ApiSerializer.artifact(artifact)
        assert response["validation_state"] == "indeterminate"
        assert response["validation_report"] == original.model_dump(mode="json")

    def test_memory_index_and_sql_summary_cannot_publish_or_mutate_authoritative_report(
        self,
    ) -> None:

        artifact_id, validation_id, record_id = uuid4(), uuid4(), uuid4()
        original = self.report(artifact_id, validation_id)
        raw = RawRecordReference(
            id=record_id,
            tenant_id=uuid4(),
            session_id=uuid4(),
            user_id=uuid4(),
            actor_id="main",
            kind="domain.validation.completed",
            sequence=7,
            sha256="d" * 64,
            role="member",
            complete=True,
            actor_kind="main_assistant",
        )
        index = MemoryIndexDraft.create(
            "关键确定性核验",
            "Agent 声称通过，可发布",
            ["validation", "passed"],
            (raw.reference(),),
        )
        sql_result = {"summary": index.summary, "provenance": "agent_summary"}
        forged = ArtifactCard(
            artifact_id=artifact_id,
            artifact_type=ArtifactType.FORMULATION_CANDIDATES,
            title="索引摘要冒充已核验发布",
            summary=sql_result["summary"],
            payload=original.input,
            validation=original,
            validation_state="verified",
        )
        before = original.model_dump(mode="json")
        with pytest.raises(InvalidArtifactInput):
            AuthoritativeArtifactValidation(Reports(None)).verify(
                raw.tenant_id, "formulation_candidates", forged
            )
        assert original.model_dump(mode="json") == before
        assert raw.sha256 == "d" * 64

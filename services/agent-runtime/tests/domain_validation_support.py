from __future__ import annotations

from uuid import UUID

from sextans.contracts import ArtifactValidationState, ValidationReport


class DomainValidationReportFactory:
    """Trusted test-double report builder at the same public boundary as the domain service."""

    def make(self, artifact_id: str | UUID, domain: str = "formulation_candidates") -> dict:
        return {
            "validation_id": "0190f000-0000-7000-8000-0000000000e1",
            "artifact_id": str(artifact_id),
            "domain": domain,
            "status": "passed",
            "scope": {
                "domain": domain,
                "covered": ["ratio.sum"],
                "limitations": ["仅通过当前编码规则"],
            },
            "input": {"components": [{"name": "碳酸乙烯酯", "ratio": 1.0}]},
            "input_hash": "sha256:" + "a" * 64,
            "rule_set_version": "sha256:" + "b" * 64,
            "implementation_version": "test-evaluator-v1",
        }

    def bind(self, card: dict, artifact_id: str | UUID, domain: str) -> dict:
        report = self.make(artifact_id, domain)
        report["artifact_payload_hash"] = ValidationReport.canonical_hash(
            card.get("payload", {})
        )
        return {
            **card,
            "artifact_id": str(artifact_id),
            "validation": report,
            "validation_state": ArtifactValidationState.VERIFIED.value,
        }


DomainValidationTestReport = DomainValidationReportFactory()

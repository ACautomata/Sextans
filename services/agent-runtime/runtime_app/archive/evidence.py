from __future__ import annotations

import hashlib
from typing import Any

from sextans_common import RawArchiveSerializer


class DeterministicEvidence:
    """Classifies report evidence without inventing missing validation metadata."""

    @staticmethod
    def capture(decision: dict[str, Any], payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        report = payload.get("validation") or payload.get("report")
        if not isinstance(report, dict):
            return None
        artifact = payload.get("artifact_card")
        if isinstance(artifact, dict):
            artifact_identity = artifact.get("artifact_id") or artifact.get("id")
        else:
            artifact_identity = None
        input_hash = report.get("input_sha256") or report.get("input_hash")
        expected_hash = hashlib.sha256(
            RawArchiveSerializer.serialize(decision.get("args")).data
        ).hexdigest()
        versions_present = bool(
            report.get("implementation_version")
            and (
                report.get("rule_set_version")
                or report.get("ruleset_version")
                or report.get("rules_version")
            )
        )
        return {
            "complete_input": decision.get("args"),
            "input_sha256": input_hash,
            "canonical_input_sha256": expected_hash,
            "complete_report": report,
            "applicability": report.get("applicability") or report.get("scope"),
            "ruleset_version": (
                report.get("rule_set_version")
                or report.get("ruleset_version")
                or report.get("rules_version")
            ),
            "rule_set_version": report.get("rule_set_version"),
            "implementation_version": report.get("implementation_version"),
            "artifact_identity": report.get("artifact_id") or artifact_identity,
            "artifact_payload_hash": report.get("artifact_payload_hash"),
            "exploration_record_identity": (
                artifact_identity if not report.get("artifact_id") else None
            ),
            "reproducibility": "verifiable" if versions_present and input_hash else "not_declared",
        }

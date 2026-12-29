from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sextans.common import Uuid7
from sextans.contracts import (
    ArtifactCard,
    ArtifactCreatedData,
    ArtifactType,
    ArtifactValidationState,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PublishedArtifact:
    payload: dict[str, Any]
    event: ArtifactCreatedData | None = None


class ArtifactPublisher:
    """Turns a tool-returned ArtifactCard into a persisted-artifact event with stable refs."""

    def publish(
        self,
        payload: dict[str, Any],
        *,
        tenant_id: str,
        tool_call_id: str,
        previous_artifacts: list[str] | None = None,
    ) -> PublishedArtifact:
        raw_card = payload.get("artifact_card")
        if not isinstance(raw_card, dict):
            return PublishedArtifact(payload=payload)
        try:
            card = ArtifactCard.model_validate(raw_card)
        except ValidationError:
            logger.warning("ignoring invalid artifact_card from tool call %s", tool_call_id)
            return PublishedArtifact(payload=payload)
        if (
            card.artifact_type
            in {
                ArtifactType.FORMULATION_CANDIDATES,
                ArtifactType.MOLECULE_CANDIDATES,
                ArtifactType.EXPERIMENT_PLANNING_REPORT,
            }
            and card.validation is None
        ):
            logger.warning("rejecting unverified candidate card from %s", tool_call_id)
            return PublishedArtifact(payload=payload)
        if card.artifact_type is ArtifactType.EXPERIMENT_PLANNING_REPORT:
            return self._publish_planning_report(
                payload, card, tenant_id=tenant_id, tool_call_id=tool_call_id
            )
        domain_candidate = card.artifact_type in {
            ArtifactType.FORMULATION_CANDIDATES,
            ArtifactType.MOLECULE_CANDIDATES,
            ArtifactType.EXPERIMENT_PLANNING_REPORT,
        }
        if domain_candidate:
            return self._publish_domain_candidate(
                payload, card, tenant_id=tenant_id, tool_call_id=tool_call_id
            )
        artifact_identity = card.artifact_id or Uuid7.new()
        artifact_id = str(artifact_identity)
        supersedes = card.supersedes_artifact_id
        known_previous = set(previous_artifacts or [])
        if supersedes is not None and str(supersedes) not in known_previous:
            logger.warning("ignoring unknown superseded artifact %s", supersedes)
            supersedes = None
        evidence_refs = list(card.refs)
        revision = card.revision + 1 if supersedes is not None else card.revision
        card = card.model_copy(
            update={
                "artifact_id": artifact_identity,
                "refs": [artifact_id, *evidence_refs],
                "supersedes_artifact_id": supersedes,
                "revision": revision,
            }
        )
        return self._result(payload, card, tenant_id, tool_call_id)

    @staticmethod
    def _publish_planning_report(
        payload: dict[str, Any],
        card: ArtifactCard,
        *,
        tenant_id: str,
        tool_call_id: str,
    ) -> PublishedArtifact:
        """Forward only verified, published planning cards verbatim; never mint or rewrite."""
        report = card.validation
        verified = (
            report is not None
            and report.passed is True
            and card.validation_state is ArtifactValidationState.VERIFIED
        )
        if payload.get("published") is not True or not verified or card.artifact_id is None:
            logger.warning(
                "rejecting unpublished or unverified planning report card from %s", tool_call_id
            )
            return PublishedArtifact(payload=payload)
        return ArtifactPublisher._result(payload, card, tenant_id, tool_call_id)

    @staticmethod
    def _publish_domain_candidate(
        payload: dict[str, Any],
        card: ArtifactCard,
        *,
        tenant_id: str,
        tool_call_id: str,
    ) -> PublishedArtifact:
        """Preserve authoritative candidate cards; only exploration gets a record id."""
        report = card.validation
        assert report is not None
        verified = card.validation_state is ArtifactValidationState.VERIFIED
        if verified and card.artifact_id is None:
            logger.warning("rejecting verified card without domain identity from %s", tool_call_id)
            return PublishedArtifact(payload=payload)
        if not verified:
            if card.artifact_id is not None or report.artifact_id is not None:
                logger.warning("rejecting exploration with verified identity from %s", tool_call_id)
                return PublishedArtifact(payload=payload)
            # This is a control-plane record id, not the verified artifact identity
            # stored in ValidationReport. The latter deliberately remains empty.
            card = card.model_copy(update={"artifact_id": Uuid7.new()})
        return ArtifactPublisher._result(payload, card, tenant_id, tool_call_id)

    @staticmethod
    def _result(
        payload: dict[str, Any], card: ArtifactCard, tenant_id: str, tool_call_id: str
    ) -> PublishedArtifact:
        artifact_id = str(card.artifact_id)
        event = ArtifactCreatedData(
            tenant_id=tenant_id,
            artifact_id=artifact_id,
            artifact_type=card.artifact_type,
            title=card.title,
            summary=card.summary,
            payload=card.payload,
            validation=card.validation,
            validation_state=card.validation_state,
            refs=list(card.refs),
            supersedes_artifact_id=card.supersedes_artifact_id,
            revision=card.revision,
            tool_call_id=tool_call_id,
        )
        return PublishedArtifact(
            payload={**payload, "artifact_card": card.model_dump(mode="json")},
            event=event,
        )

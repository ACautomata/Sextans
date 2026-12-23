from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sextans_common import Uuid7
from sextans_contracts import ArtifactCard, ArtifactCreatedData, ArtifactType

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
            card.artifact_type in {ArtifactType.FORMULATION_CANDIDATES, ArtifactType.MOLECULE_CANDIDATES}
            and card.validation is None
        ):
            logger.warning("rejecting unverified candidate card from %s", tool_call_id)
            return PublishedArtifact(payload=payload)
        artifact_id = str(card.artifact_id or Uuid7.new())
        supersedes = card.supersedes_artifact_id
        known_previous = set(previous_artifacts or [])
        if supersedes is not None and str(supersedes) not in known_previous:
            logger.warning("ignoring unknown superseded artifact %s", supersedes)
            supersedes = None
        evidence_refs = list(card.refs)
        revision = card.revision + 1 if supersedes is not None else card.revision
        card = card.model_copy(
            update={
                "refs": [artifact_id, *evidence_refs],
                "supersedes_artifact_id": supersedes,
                "revision": revision,
            }
        )
        event = ArtifactCreatedData(
            tenant_id=tenant_id,
            artifact_id=artifact_id,
            artifact_type=card.artifact_type,
            title=card.title,
            summary=card.summary,
            payload=card.payload,
            validation=card.validation,
            validation_state=card.validation_state,
            refs=[artifact_id, *evidence_refs],
            supersedes_artifact_id=supersedes,
            revision=revision,
            tool_call_id=tool_call_id,
        )
        dumped_card = card.model_dump(mode="json")
        dumped_card["artifact_id"] = artifact_id
        return PublishedArtifact(
            payload={**payload, "artifact_card": dumped_card},
            event=event,
        )

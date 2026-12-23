from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sextans_contracts import ArtifactCard, ValidationReport

from application.artifact.model import InvalidArtifactInput


class ValidationAuthorizer(Protocol):
    def fetch(
        self, tenant_id: UUID, validation_id: UUID, domain: str
    ) -> ValidationReport | None: ...


@dataclass(frozen=True)
class VerifiedPublication:
    report: ValidationReport
    payload: dict


class AuthoritativeArtifactValidation:
    """Control-plane gate: events carry references, never trusted pass credentials."""

    def __init__(self, reports: ValidationAuthorizer) -> None:
        self._reports = reports

    def verify(self, tenant_id: UUID, artifact_type: str, card: ArtifactCard) -> VerifiedPublication:
        if card.validation is None:
            raise InvalidArtifactInput("领域产物必须引用权威核验报告")
        report = self._reports.fetch(
            tenant_id, UUID(card.validation.validation_id), artifact_type
        )
        if report is None:
            raise InvalidArtifactInput("权威核验报告不存在或不属于当前租户")
        if not report.passed or report.artifact_id != str(card.artifact_id):
            raise InvalidArtifactInput("核验报告未通过或未绑定该产物身份")
        expected = card.validation.model_copy(update={"artifact_id": report.artifact_id})
        if report.domain != artifact_type or report != expected:
            raise InvalidArtifactInput("产物核验报告与权威报告或产物类型不一致")
        return VerifiedPublication(report=report, payload=card.payload)

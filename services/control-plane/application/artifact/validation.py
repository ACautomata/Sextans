from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sextans.contracts import ArtifactCard, ValidationReport

from application.artifact.model import InvalidArtifactInput


class ValidationAuthorizer(Protocol):
    def fetch(
        self, tenant_id: UUID, validation_id: UUID, domain: str
    ) -> ArtifactCard | None: ...


@dataclass(frozen=True)
class VerifiedPublication:
    report: ValidationReport
    payload: dict


class AuthoritativeArtifactValidation:
    """Match the complete public card, not an agent-reusable pass credential."""

    def __init__(self, reports: ValidationAuthorizer) -> None:
        self._reports = reports

    def verify(
        self, tenant_id: UUID, artifact_type: str, card: ArtifactCard
    ) -> VerifiedPublication:
        if card.validation is None:
            raise InvalidArtifactInput("领域产物必须引用权威核验报告")
        authoritative = self._reports.fetch(
            tenant_id, UUID(card.validation.validation_id), artifact_type
        )
        if authoritative is None or authoritative.validation is None:
            raise InvalidArtifactInput("权威核验报告不存在或不属于当前租户")
        report = authoritative.validation
        if report.domain != artifact_type or card.validation != report:
            raise InvalidArtifactInput("产物核验报告与权威报告或产物类型不一致")
        if artifact_type == "experiment_planning_report" and not report.passed:
            raise InvalidArtifactInput("实验规划报告核验未通过或无法判定，不能发布")
        original = authoritative
        if not report.passed:
            # Exploration has no verified artifact identity. The runtime may add
            # a control-plane record id, but cannot change any other card field.
            original = authoritative.model_copy(update={"artifact_id": card.artifact_id})
        if card != original:
            raise InvalidArtifactInput("产物卡片与权威服务保存的原始卡片不一致")
        if report.passed:
            if report.artifact_id != str(card.artifact_id) or not report.binds_payload(
                card.payload
            ):
                raise InvalidArtifactInput("产物载荷与权威报告输入哈希或完整载荷绑定不一致")
        else:
            if authoritative.artifact_id is not None or report.artifact_id is not None:
                raise InvalidArtifactInput("权威探索记录不能绑定已核验产物身份")
            if report.artifact_state != card.validation_state:
                raise InvalidArtifactInput("探索记录不能冒充已核验候选")
            # The runtime assigns a control-plane record id only after retrieving
            # the domain-owned card. It must not alter the report or any content.
        return VerifiedPublication(report=report, payload=card.payload)

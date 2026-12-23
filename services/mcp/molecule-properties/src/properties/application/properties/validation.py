from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

from sextans_common import Uuid7
from sextans_contracts import (
    ExcludedCandidate,
    RankCandidate,
    RankCriteria,
    ValidationIssue,
    ValidationReport,
    ValidationScope,
    ValidationStatus,
)

from properties.application.properties.ranking import PROPERTY_IMPLEMENTATION_VERSION


class MoleculeValidation:
    """Binds deterministic ranking findings to one canonical proposal."""

    def build(
        self,
        candidates: list[RankCandidate],
        criteria: RankCriteria,
        warnings: list[ValidationIssue],
        excluded: list[ExcludedCandidate],
        artifact_id: UUID | None = None,
    ) -> ValidationReport:
        proposal = {
            "candidates": [candidate.model_dump(mode="json") for candidate in candidates],
            "criteria": criteria.model_dump(mode="json"),
        }
        violations = [
            ValidationIssue(
                code="invalid_molecular_structure" if "结构" in item.reason else "molecule_excluded",
                kind="violation",
                message=item.reason,
                input_ref=f"candidates[molecule_id={item.molecule_id}]",
            )
            for item in excluded
            if "缺少性质" not in item.reason
        ]
        indeterminate = [
            ValidationIssue(
                code="property_indeterminate",
                kind="indeterminate",
                message=item.reason,
                input_ref=f"candidates[molecule_id={item.molecule_id}].properties",
            )
            for item in excluded
            if "缺少性质" in item.reason
        ]
        return ValidationReport(
            validation_id=str(Uuid7.new()),
            domain="molecule_candidates",
            artifact_id=str(artifact_id) if artifact_id else None,
            status=self._status(violations, indeterminate, warnings),
            scope=ValidationScope(
                domain="分子结构与筛选条件",
                covered=[
                    "SMILES 可解析性",
                    "带版本的确定性物性",
                    "已编码范围与加权排序",
                ],
                limitations=[
                    "通过仅表示符合当前编码规则，不证明可合成、绝对安全或实验成功",
                    "没有 SMILES 的自报性质保留外部来源，不宣称由领域服务计算",
                ],
                required_inputs=["candidates.molecule_id", "criteria.weights"],
            ),
            input=proposal,
            input_hash=self.hash(proposal),
            rule_set_version="molecule-ranking.v1",
            implementation_version=PROPERTY_IMPLEMENTATION_VERSION,
            violations=violations,
            warnings=warnings,
            indeterminate=indeterminate,
        )

    @staticmethod
    def _status(
        violations: list[ValidationIssue],
        indeterminate: list[ValidationIssue],
        warnings: list[ValidationIssue],
    ) -> ValidationStatus:
        if violations:
            return ValidationStatus.FAILED
        if indeterminate:
            return ValidationStatus.INDETERMINATE
        if warnings:
            return ValidationStatus.PASSED_WITH_WARNINGS
        return ValidationStatus.PASSED

    @staticmethod
    def hash(value: Any) -> str:
        canonical = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        return f"sha256:{hashlib.sha256(canonical).hexdigest()}"

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite

from sextans_contracts import (
    SUPPORTED_PROPERTIES,
    ExcludedCandidate,
    PropertySource,
    RankCandidate,
    RankCriteria,
    RankedCandidate,
    ValidationIssue,
)

from properties.application.properties.model import InvalidSmiles, Molecule

PROPERTY_LABELS: dict[str, str] = {
    "molecular_weight": "分子量",
    "homo_ev": "HOMO 能级",
    "lumo_ev": "LUMO 能级",
    "logp": "logP",
    "tpsa": "拓扑极性表面积",
    "hbd": "氢键供体数",
    "hba": "氢键受体数",
    "rotatable_bonds": "可旋转键数",
    "heavy_atom_count": "重原子数",
}


PROPERTY_IMPLEMENTATION_VERSION = "molecule-properties.smiles-v1"


@dataclass(frozen=True)
class RankingOutcome:
    ranked: list[RankedCandidate] = field(default_factory=list)
    excluded: list[ExcludedCandidate] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)


@dataclass(frozen=True)
class PreparedCandidate:
    candidate: RankCandidate
    property_sources: dict[str, PropertySource]


class CandidateRanker:
    """Deterministic weighted ranking over candidate properties.

    Positive weights prefer higher values, negative weights prefer lower values.
    Each weighted property is min-max normalised across the eligible candidates.
    """

    def rank(self, candidates: list[RankCandidate], criteria: RankCriteria) -> RankingOutcome:
        eligible, excluded, warnings = self._filter(candidates, criteria)
        if not eligible:
            return RankingOutcome(ranked=[], excluded=excluded, warnings=warnings)
        bounds = self._bounds(eligible, criteria)
        scored = [(self._score(item.candidate, criteria, bounds), item) for item in eligible]
        scored.sort(key=lambda item: (-item[0], item[1].candidate.molecule_id))
        ranked = [
            RankedCandidate(
                rank=position,
                molecule_id=item.candidate.molecule_id,
                name=item.candidate.name,
                smiles=item.candidate.smiles,
                properties=item.candidate.properties,
                property_sources=item.property_sources,
                score=round(score, 4),
                rationale=self._rationale(item.candidate, criteria),
            )
            for position, (score, item) in enumerate(scored[: criteria.top_k], start=1)
        ]
        return RankingOutcome(ranked=ranked, excluded=excluded, warnings=warnings)

    def _filter(
        self, candidates: list[RankCandidate], criteria: RankCriteria
    ) -> tuple[list[PreparedCandidate], list[ExcludedCandidate], list[ValidationIssue]]:
        eligible: list[PreparedCandidate] = []
        excluded: list[ExcludedCandidate] = []
        warnings: list[ValidationIssue] = []
        needed = list(dict.fromkeys([*criteria.weights, *criteria.ranges]))
        for index, candidate in enumerate(candidates):
            prepared, exclusion, candidate_warnings = self._prepare(candidate, needed, index)
            warnings.extend(candidate_warnings)
            if exclusion is not None:
                excluded.append(exclusion)
                continue
            assert prepared is not None
            range_reason = self._range_violation(prepared.candidate, criteria)
            if range_reason is not None:
                excluded.append(
                    ExcludedCandidate(
                        molecule_id=candidate.molecule_id,
                        reason=range_reason,
                        code="hard_constraint_failed",
                        input_ref=f"candidates[{index}].properties",
                    )
                )
                continue
            eligible.append(prepared)
        return eligible, excluded, warnings

    def _prepare(
        self, candidate: RankCandidate, needed: list[str], index: int
    ) -> tuple[PreparedCandidate | None, ExcludedCandidate | None, list[ValidationIssue]]:
        properties = dict(candidate.properties)
        sources = {name: PropertySource(source="external") for name in properties}
        missing = [name for name in needed if name not in properties]
        warnings: list[ValidationIssue] = []
        computable = [
            name
            for name in needed
            if name in properties and candidate.smiles and name in SUPPORTED_PROPERTIES
        ]
        if computable:
            try:
                computed_values = Molecule.parse(candidate.smiles).properties(computable)
            except InvalidSmiles as exc:
                return None, self._invalid(candidate, index, str(exc)), []
            for name, value in computed_values.items():
                reported = properties[name]
                if isfinite(float(reported)) and abs(float(reported) - value) > 1e-6:
                    warnings.append(
                        ValidationIssue(
                            code="self_reported_property_conflict",
                            kind="warning",
                            message=(
                                f"自报{PROPERTY_LABELS.get(name, name)}与计算值冲突，"
                                "已采用计算值"
                            ),
                            input_ref=f"candidates[{index}].properties.{name}",
                            details={"reported": reported, "computed": value},
                        )
                    )
                properties[name] = value
                sources[name] = PropertySource(
                    source="computed", implementation_version=PROPERTY_IMPLEMENTATION_VERSION
                )
        if missing and candidate.smiles:
            try:
                computed = Molecule.parse(candidate.smiles).properties(missing)
            except InvalidSmiles as exc:
                return None, self._invalid(candidate, index, str(exc)), []
            properties.update(computed)
            sources.update(
                {
                    name: PropertySource(
                        source="computed", implementation_version=PROPERTY_IMPLEMENTATION_VERSION
                    )
                    for name in computed
                }
            )
            missing = [name for name in needed if name not in properties]
        if missing:
            return (
                None,
                ExcludedCandidate(
                    molecule_id=candidate.molecule_id,
                    reason=f"缺少性质数据：{'、'.join(PROPERTY_LABELS.get(m, m) for m in missing)}",
                    code="property_indeterminate",
                    input_ref=f"candidates[{index}].properties",
                ),
                [],
            )
        for name, value in properties.items():
            if not isfinite(float(value)):
                return (
                    None,
                    ExcludedCandidate(
                        molecule_id=candidate.molecule_id,
                        reason=f"性质数据无效：{PROPERTY_LABELS.get(name, name)}",
                        code="property_indeterminate",
                        input_ref=f"candidates[{index}].properties.{name}",
                    ),
                    [],
                )
        prepared = candidate.model_copy(update={"properties": properties})
        return PreparedCandidate(prepared, sources), None, warnings

    @staticmethod
    def _invalid(candidate: RankCandidate, index: int, message: str) -> ExcludedCandidate:
        return ExcludedCandidate(
            molecule_id=candidate.molecule_id,
            reason=f"无法解析的分子结构：{message}",
            code="invalid_molecular_structure",
            input_ref=f"candidates[{index}].smiles",
        )

    def _range_violation(self, candidate: RankCandidate, criteria: RankCriteria) -> str | None:
        for name, bounds in criteria.ranges.items():
            value = candidate.properties[name]
            if bounds.min is not None and value < bounds.min:
                return (
                    f"{PROPERTY_LABELS.get(name, name)} {value:g} 超出筛选范围"
                    f"（下限 {bounds.min:g}）"
                )
            if bounds.max is not None and value > bounds.max:
                return (
                    f"{PROPERTY_LABELS.get(name, name)} {value:g} 超出筛选范围"
                    f"（上限 {bounds.max:g}）"
                )
        return None

    def _bounds(
        self, candidates: list[RankCandidate], criteria: RankCriteria
    ) -> dict[str, tuple[float, float]]:
        bounds: dict[str, tuple[float, float]] = {}
        for name in criteria.weights:
            values = [item.candidate.properties[name] for item in candidates]
            bounds[name] = (min(values), max(values))
        return bounds

    def _score(
        self,
        candidate: RankCandidate,
        criteria: RankCriteria,
        bounds: dict[str, tuple[float, float]],
    ) -> float:
        score = 0.0
        for name, weight in criteria.weights.items():
            low, high = bounds[name]
            value = candidate.properties[name]
            normalised = 0.5 if high == low else (value - low) / (high - low)
            if weight >= 0:
                score += weight * normalised
            else:
                score += abs(weight) * (1.0 - normalised)
        return score

    def _rationale(self, candidate: RankCandidate, criteria: RankCriteria) -> str:
        parts: list[str] = []
        for name, weight in criteria.weights.items():
            label = PROPERTY_LABELS.get(name, name)
            direction = "越高越好" if weight >= 0 else "越低越好"
            value = candidate.properties[name]
            parts.append(f"{label} {value:g}（权重 {weight:+g}，{direction}）")
        return "；".join(parts)

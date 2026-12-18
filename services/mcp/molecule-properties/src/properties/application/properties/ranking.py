from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite

from sextans_contracts import ExcludedCandidate, RankCandidate, RankCriteria, RankedCandidate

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


@dataclass(frozen=True)
class RankingOutcome:
    ranked: list[RankedCandidate] = field(default_factory=list)
    excluded: list[ExcludedCandidate] = field(default_factory=list)


class CandidateRanker:
    """Deterministic weighted ranking over candidate properties.

    Positive weights prefer higher values, negative weights prefer lower values.
    Each weighted property is min-max normalised across the eligible candidates.
    """

    def rank(self, candidates: list[RankCandidate], criteria: RankCriteria) -> RankingOutcome:
        eligible, excluded = self._filter(candidates, criteria)
        if not eligible:
            return RankingOutcome(ranked=[], excluded=excluded)
        bounds = self._bounds(eligible, criteria)
        scored = [
            (self._score(candidate, criteria, bounds), candidate) for candidate in eligible
        ]
        scored.sort(key=lambda item: (-item[0], item[1].molecule_id))
        ranked = [
            RankedCandidate(
                rank=position,
                molecule_id=candidate.molecule_id,
                name=candidate.name,
                smiles=candidate.smiles,
                properties=candidate.properties,
                score=round(score, 4),
                rationale=self._rationale(candidate, criteria),
            )
            for position, (score, candidate) in enumerate(scored[: criteria.top_k], start=1)
        ]
        return RankingOutcome(ranked=ranked, excluded=excluded)

    def _filter(
        self, candidates: list[RankCandidate], criteria: RankCriteria
    ) -> tuple[list[RankCandidate], list[ExcludedCandidate]]:
        eligible: list[RankCandidate] = []
        excluded: list[ExcludedCandidate] = []
        needed = list(dict.fromkeys([*criteria.weights, *criteria.ranges]))
        for candidate in candidates:
            prepared, reason = self._prepare(candidate, needed)
            if reason is not None:
                excluded.append(ExcludedCandidate(molecule_id=candidate.molecule_id, reason=reason))
                continue
            assert prepared is not None
            range_reason = self._range_violation(prepared, criteria)
            if range_reason is not None:
                excluded.append(
                    ExcludedCandidate(molecule_id=candidate.molecule_id, reason=range_reason)
                )
                continue
            eligible.append(prepared)
        return eligible, excluded

    def _prepare(
        self, candidate: RankCandidate, needed: list[str]
    ) -> tuple[RankCandidate | None, str | None]:
        properties = dict(candidate.properties)
        missing = [name for name in needed if name not in properties]
        if missing and candidate.smiles:
            try:
                computed = Molecule.parse(candidate.smiles).properties(missing)
            except InvalidSmiles:
                return None, "无法解析的分子结构"
            properties.update(computed)
            missing = [name for name in needed if name not in properties]
        if missing:
            return None, f"缺少性质数据：{'、'.join(PROPERTY_LABELS.get(m, m) for m in missing)}"
        for name, value in properties.items():
            if not isfinite(float(value)):
                return None, f"性质数据无效：{PROPERTY_LABELS.get(name, name)}"
        return candidate.model_copy(update={"properties": properties}), None

    def _range_violation(
        self, candidate: RankCandidate, criteria: RankCriteria
    ) -> str | None:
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
            values = [candidate.properties[name] for candidate in candidates]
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

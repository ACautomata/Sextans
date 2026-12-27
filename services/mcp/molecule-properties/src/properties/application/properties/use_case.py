from __future__ import annotations

from math import isfinite

from sextans.common import Uuid7
from sextans.contracts import (
    SUPPORTED_PROPERTIES,
    ArtifactCard,
    ArtifactType,
    ComputePropertiesOutput,
    ExcludedCandidate,
    MoleculeProperties,
    RankCandidate,
    RankCandidatesOutput,
    RankCriteria,
    RankedCandidate,
)

from properties.application.properties.conformer import (
    ConformerCalculator,
    ConformerGenerator,
)
from properties.application.properties.model import (
    InvalidPropertyRequest,
    InvalidSmiles,
    Molecule,
)
from properties.application.properties.publication import MoleculePublication, PublicationRepository
from properties.application.properties.ranking import CandidateRanker
from properties.application.properties.validation import MoleculeValidation


class ComputeProperties:
    """Stateless use case: compute deterministic properties for a batch of SMILES."""

    def __init__(self, conformer_generator: ConformerGenerator | None = None) -> None:
        self._conformer = ConformerCalculator(conformer_generator)

    def execute(
        self,
        smiles: list[str],
        properties: list[str],
        include_conformer: bool = False,
    ) -> ComputePropertiesOutput:
        if not smiles:
            raise InvalidPropertyRequest("smiles 不能为空")
        if len(smiles) > 200:
            raise InvalidPropertyRequest("一次最多计算 200 个分子")
        if not properties:
            raise InvalidPropertyRequest("properties 不能为空")
        requested = list(dict.fromkeys(properties))
        unknown = [name for name in requested if name not in SUPPORTED_PROPERTIES]
        if unknown:
            raise InvalidPropertyRequest(f"不支持的性质：{'、'.join(unknown)}")
        results: list[MoleculeProperties] = []
        valid_count = 0
        invalid_count = 0
        for item in smiles:
            try:
                molecule = Molecule.parse(item)
            except InvalidSmiles as exc:
                invalid_count += 1
                results.append(
                    MoleculeProperties(
                        smiles=item,
                        valid=False,
                        error=str(exc),
                        error_code="invalid_smiles",
                    )
                )
                continue
            valid_count += 1
            conformer = self._conformer.calculate(item, requested=include_conformer)
            results.append(
                MoleculeProperties(
                    smiles=item,
                    valid=True,
                    molecular_formula=molecule.molecular_formula(),
                    molecular_weight=molecule.molecular_weight(),
                    properties=molecule.properties(requested),
                    conformer=conformer.conformer,
                    conformer_error=conformer.error,
                )
            )
        summary = f"共计算 {len(smiles)} 个分子，成功 {valid_count} 个，无效 {invalid_count} 个"
        return ComputePropertiesOutput(
            results=results,
            valid_count=valid_count,
            invalid_count=invalid_count,
            summary=summary,
        )


class RankCandidates:
    """Stateless use case: rank candidates by weighted criteria and build an artifact card."""

    def execute(
        self, candidates: list[RankCandidate], criteria: RankCriteria
    ) -> RankCandidatesOutput:
        output = self._evaluate(candidates, criteria)
        return output.model_copy(update={"artifact_card": None})

    async def publish(
        self,
        repository: PublicationRepository,
        tenant_id,
        operation_id: str,
        candidates: list[RankCandidate],
        criteria: RankCriteria,
    ) -> RankCandidatesOutput:
        artifact_id = Uuid7.new()
        output = self._evaluate(candidates, criteria, artifact_id)
        publication = await repository.publish(
            tenant_id, MoleculePublication(operation_id, output.validation, output.artifact_card)
        )
        return output.model_copy(
            update={"validation": publication.report, "artifact_card": publication.card}
        )

    def _evaluate(
        self, candidates: list[RankCandidate], criteria: RankCriteria, artifact_id=None
    ) -> RankCandidatesOutput:
        if not candidates:
            raise InvalidPropertyRequest("candidates 不能为空")
        if len(candidates) > 200:
            raise InvalidPropertyRequest("一次最多排序 200 个候选分子")
        if not criteria.weights:
            raise InvalidPropertyRequest("criteria.weights 不能为空")
        for name, weight in criteria.weights.items():
            if name not in SUPPORTED_PROPERTIES:
                raise InvalidPropertyRequest(f"不支持的性质：{name}")
            if not isfinite(float(weight)):
                raise InvalidPropertyRequest(f"权重无效：{name}")
        for name in criteria.ranges:
            if name not in SUPPORTED_PROPERTIES:
                raise InvalidPropertyRequest(f"不支持的性质：{name}")
        outcome = CandidateRanker().rank(candidates, criteria)
        validation = MoleculeValidation().build(
            candidates, criteria, outcome.warnings, outcome.excluded
        )
        summary = self._summary(outcome.ranked, outcome.excluded)
        card = (
            self._artifact_card(
                outcome.ranked,
                outcome.excluded,
                criteria,
                summary,
                validation,
                artifact_id,
            )
            if artifact_id is not None
            else None
        )
        return RankCandidatesOutput(
            ranked=outcome.ranked,
            excluded=outcome.excluded,
            criteria=criteria,
            artifact_card=card,
            validation=validation,
            summary=summary,
        )

    @staticmethod
    def _summary(ranked: list[RankedCandidate], excluded: list[ExcludedCandidate]) -> str:
        if not ranked:
            if excluded:
                return f"没有满足条件的候选分子，已排除 {len(excluded)} 个"
            return "没有满足条件的候选分子"
        top = "、".join(item.molecule_id for item in ranked[:3])
        text = f"已按 {len(ranked)} 个候选分子排序，前列：{top}"
        if excluded:
            text += f"，排除 {len(excluded)} 个"
        return text

    @staticmethod
    def _artifact_card(
        ranked: list[RankedCandidate],
        excluded: list[ExcludedCandidate],
        criteria: RankCriteria,
        summary: str,
        validation,
        artifact_id,
    ) -> ArtifactCard:
        payload = {
            "candidates": [
                {
                    "molecule_id": item.molecule_id,
                    "name": item.name,
                    "smiles": item.smiles,
                    "properties": item.properties,
                    "property_sources": {
                        key: value.model_dump(mode="json")
                        for key, value in item.property_sources.items()
                    },
                    "rank": item.rank,
                    "score": item.score,
                    "rationale": item.rationale,
                }
                for item in ranked
            ],
            "excluded": [item.model_dump(mode="json") for item in excluded],
            "criteria": criteria.model_dump(mode="json"),
        }

        if ranked and validation.passed:
            validation = validation.bind_artifact(artifact_id, payload)
            return ArtifactCard(
                artifact_type=ArtifactType.MOLECULE_CANDIDATES,
                artifact_id=artifact_id,
                validation=validation,
                validation_state="verified",
                title=f"候选分子（{len(ranked)} 个）",
                summary=summary,
                payload=payload,
            )
        return ArtifactCard(
            artifact_type=ArtifactType.MOLECULE_CANDIDATES,
            title=f"探索记录：{validation.status.value}",
            summary="仅供修正，不是已核验候选；不能确认为正式候选",
            payload=validation.input,
            validation=validation,
            validation_state=validation.artifact_state,
        )

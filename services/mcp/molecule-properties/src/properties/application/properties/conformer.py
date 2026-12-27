from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from sextans.contracts import ConformerError, MoleculeConformer

ConformerErrorCode = Literal["invalid_structure", "embedding_failed", "generator_unavailable"]


class ConformerUnavailable(ValueError):
    """Raised by a conformer port when a molecule cannot be embedded deterministically."""

    def __init__(self, code: ConformerErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ConformerGenerator(Protocol):
    """Domain port for deterministic 3D conformer generation; adapters own the chemistry engine."""

    def generate(self, smiles: str) -> MoleculeConformer: ...


@dataclass(frozen=True)
class ConformerOutcome:
    conformer: MoleculeConformer | None = None
    error: ConformerError | None = None


class ConformerCalculator:
    """Owns the observable conformer rules: request gating and structured failure mapping."""

    def __init__(self, generator: ConformerGenerator | None) -> None:
        self._generator = generator

    def calculate(self, smiles: str, *, requested: bool) -> ConformerOutcome:
        if not requested:
            return ConformerOutcome()
        if self._generator is None:
            return ConformerOutcome(
                error=ConformerError(code="generator_unavailable", message="构象生成器未配置")
            )
        try:
            return ConformerOutcome(conformer=self._generator.generate(smiles))
        except ConformerUnavailable as exc:
            return ConformerOutcome(error=ConformerError(code=exc.code, message=str(exc)))

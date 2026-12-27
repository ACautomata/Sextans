from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sextans.contracts.artifacts import (
    CANDIDATE_RANK_MIN,
    TOP_K_MAX,
    TOP_K_MIN,
    ArtifactCard,
)
from sextans.contracts.mcp import NumericRange
from sextans.contracts.validation import ValidationReport
from sextans.contracts.version import SCHEMA_VERSION

SUPPORTED_PROPERTIES = (
    "molecular_weight",
    "homo_ev",
    "lumo_ev",
    "logp",
    "tpsa",
    "hbd",
    "hba",
    "rotatable_bonds",
    "heavy_atom_count",
)


class ComputePropertiesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: list[str] = Field(min_length=1, max_length=200)
    properties: list[str] = Field(min_length=1, max_length=20)
    include_conformer: bool = False


class ConformerAtom(BaseModel):
    """One atom with deterministic 3D coordinates in angstrom."""

    model_config = ConfigDict(extra="forbid")

    element: str = Field(min_length=1, max_length=3)
    x: float
    y: float
    z: float


class ConformerBond(BaseModel):
    """Bond connectivity referencing indices in the conformer atom list."""

    model_config = ConfigDict(extra="forbid")

    a: int = Field(ge=0)
    b: int = Field(ge=0)
    order: float = Field(gt=0, le=3)
    aromatic: bool = False


class MoleculeConformer(BaseModel):
    """Deterministic 3D conformer with explicit hydrogens and rounded coordinates."""

    model_config = ConfigDict(extra="forbid")

    method: str = Field(min_length=1, max_length=100)
    seed: int
    units: Literal["angstrom"] = "angstrom"
    atoms: list[ConformerAtom] = Field(min_length=1)
    bonds: list[ConformerBond] = Field(default_factory=list)


class ConformerError(BaseModel):
    """Structured reason why conformer generation did not produce coordinates."""

    model_config = ConfigDict(extra="forbid")

    code: Literal["invalid_structure", "embedding_failed", "generator_unavailable"]
    message: str = Field(min_length=1, max_length=500)


class MoleculeProperties(BaseModel):
    smiles: str
    valid: bool
    molecular_formula: str | None = None
    molecular_weight: float | None = None
    properties: dict[str, float] = Field(default_factory=dict)
    conformer: MoleculeConformer | None = None
    conformer_error: ConformerError | None = None
    error: str | None = None
    error_code: Literal["invalid_smiles"] | None = None


class ComputePropertiesOutput(BaseModel):
    """Batch property computation; invalid molecules are reported per item."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    results: list[MoleculeProperties] = Field(default_factory=list)
    valid_count: int = 0
    invalid_count: int = 0
    summary: str


class RankCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    molecule_id: str = Field(min_length=1, max_length=100)
    name: str | None = None
    smiles: str | None = None
    properties: dict[str, float] = Field(default_factory=dict)


class RankCriteria(BaseModel):
    """Weighted ranking criteria: positive weight prefers higher values, negative prefers lower."""

    model_config = ConfigDict(extra="forbid")

    weights: dict[str, float] = Field(min_length=1)
    ranges: dict[str, NumericRange] = Field(default_factory=dict)
    top_k: int = Field(default=10, ge=TOP_K_MIN, le=TOP_K_MAX)


class RankCandidatesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidates: list[RankCandidate] = Field(min_length=1, max_length=200)
    criteria: RankCriteria


class PropertySource(BaseModel):
    """Whether a ranking value was recomputed or remains externally supplied."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["computed", "external"]
    implementation_version: str | None = None


class RankedCandidate(BaseModel):
    rank: int = Field(ge=CANDIDATE_RANK_MIN)
    molecule_id: str
    name: str | None = None
    smiles: str | None = None
    properties: dict[str, float] = Field(default_factory=dict)
    property_sources: dict[str, PropertySource] = Field(default_factory=dict)
    score: float
    rationale: str


class ExcludedCandidate(BaseModel):
    molecule_id: str
    reason: str
    code: Literal[
        "invalid_molecular_structure",
        "hard_constraint_failed",
        "property_indeterminate",
    ]
    input_ref: str


class RankCandidatesOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    ranked: list[RankedCandidate] = Field(default_factory=list)
    excluded: list[ExcludedCandidate] = Field(default_factory=list)
    criteria: RankCriteria
    artifact_card: ArtifactCard | None = None
    validation: ValidationReport
    summary: str


__all__ = [
    "SUPPORTED_PROPERTIES",
    "ComputePropertiesInput",
    "ComputePropertiesOutput",
    "ConformerAtom",
    "ConformerBond",
    "ConformerError",
    "ExcludedCandidate",
    "MoleculeConformer",
    "MoleculeProperties",
    "RankCandidate",
    "RankCandidatesInput",
    "RankCandidatesOutput",
    "RankCriteria",
    "RankedCandidate",
    "PropertySource",
]

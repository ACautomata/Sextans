from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sextans_contracts.version import SCHEMA_VERSION


class MCPErrorCode(StrEnum):
    """Fixed error-code enum shared by every MCP tool."""

    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    DATA_MISSING = "DATA_MISSING"
    TIMEOUT = "TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    DOMAIN_VALIDATION_FAILED = "DOMAIN_VALIDATION_FAILED"
    DOMAIN_INDETERMINATE = "DOMAIN_INDETERMINATE"


class MCPError(BaseModel):
    code: MCPErrorCode
    message: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class MCPErrorEnvelope(BaseModel):
    """Unified tool failure envelope: tools never raise bare exceptions."""

    ok: Literal[False] = False
    error: MCPError

    @classmethod
    def failure(
        cls,
        code: MCPErrorCode,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return cls(
            error=MCPError(
                code=code,
                message=message,
                retryable=retryable,
                details=details or {},
            )
        ).model_dump(mode="json")


class NumericRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min: float | None = None
    max: float | None = None


class CompoundFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    molecular_weight_min: float | None = None
    molecular_weight_max: float | None = None
    source: str | None = None
    property_ranges: dict[str, NumericRange] = Field(default_factory=dict)


class SearchCompoundsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=200)
    filters: CompoundFilters | None = None
    top_k: int = Field(default=10, ge=1, le=100)


class CompoundRecord(BaseModel):
    compound_id: str
    name: str
    cas_number: str | None = None
    smiles: str | None = None
    molecular_formula: str | None = None
    molecular_weight: float | None = None
    properties: dict[str, Any] = Field(default_factory=dict)
    source: str | None = None


class SearchCompoundsOutput(BaseModel):
    """Search result; "no results" is a successful empty list, not an error."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    query: str
    items: list[CompoundRecord] = Field(default_factory=list)
    total: int = 0
    summary: str


class GetCompoundInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    compound_id: str = Field(min_length=1, max_length=100)


class GetCompoundOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    compound: CompoundRecord
    summary: str


class ImportCompoundsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    format: Literal["csv", "xlsx"] | None = None


class ImportCompoundsOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    imported: int = 0
    skipped: int = 0
    total: int = 0
    summary: str


__all__ = [
    "CompoundFilters",
    "CompoundRecord",
    "GetCompoundInput",
    "GetCompoundOutput",
    "ImportCompoundsInput",
    "ImportCompoundsOutput",
    "MCPError",
    "MCPErrorCode",
    "MCPErrorEnvelope",
    "NumericRange",
    "SearchCompoundsInput",
    "SearchCompoundsOutput",
]

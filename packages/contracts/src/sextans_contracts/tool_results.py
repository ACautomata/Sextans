from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sextans_contracts.validation import ValidationScope, ValidationStatus


class MemoryIndexSuggestion(BaseModel):
    """An ignorable hint. Identity and raw record references are bound by runtime."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["memory.index.suggested"] = "memory.index.suggested"
    suggestion_id: UUID | None = None
    reason: str = Field(min_length=1, max_length=2000)
    summary: str = Field(default="", max_length=12000)
    tags: list[str] = Field(default_factory=list, max_length=50)
    operation: dict[str, Any] = Field(default_factory=dict)
    # Domain services may carry runtime-provided refs in a test or adapter, never mint them.
    raw_record_refs: list[UUID] = Field(default_factory=list, max_length=100, exclude=True)


class ValidationCompleted(BaseModel):
    """Validation evidence, not a capability to publish an artifact."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["domain.validation.completed"] = "domain.validation.completed"
    declaration_id: UUID | None = None
    validation_id: str
    status: ValidationStatus
    facts: dict[str, Any] = Field(default_factory=dict)
    scope: ValidationScope
    input_refs: list[str] = Field(min_length=1, max_length=100)
    rule_set_version: str = Field(min_length=1, max_length=200)
    implementation_version: str = Field(min_length=1, max_length=200)


DeclarativeToolEvent = MemoryIndexSuggestion | ValidationCompleted


class ToolResultEnvelope(BaseModel):
    """Versioned MCP transport: business data is independent from declared facts."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["mcp.tool-result.v1"] = "mcp.tool-result.v1"
    data: dict[str, Any]
    declarations: list[DeclarativeToolEvent] = Field(default_factory=list, max_length=100)

    @classmethod
    def wrap(
        cls, data: dict[str, Any], declarations: list[DeclarativeToolEvent] | None = None
    ) -> ToolResultEnvelope:
        if data.get("schema_version") == "mcp.tool-result.v1" and "data" in data:
            return cls.model_validate(data)
        return cls(data=data, declarations=declarations or [])

    @staticmethod
    def legacy_data(result: ToolResultEnvelope | dict[str, Any]) -> dict[str, Any]:
        return result.data if isinstance(result, ToolResultEnvelope) else result


__all__ = [
    "DeclarativeToolEvent",
    "MemoryIndexSuggestion",
    "ToolResultEnvelope",
    "ValidationCompleted",
]


class DomainDeclarationFactory:
    """Domain facts only; no runtime, Redis, archive or ReAct concepts."""

    @staticmethod
    def properties(data: dict[str, Any]) -> ToolResultEnvelope:
        if not data.get("ok"):
            return ToolResultEnvelope.wrap(data)
        summary = str(data.get("summary", "确定性物性计算"))
        return ToolResultEnvelope.wrap(
            data,
            [
                MemoryIndexSuggestion(
                    reason="保留可复现的确定性物性计算依据",
                    summary=summary,
                    tags=["properties", "deterministic"],
                    operation={"tool_name": "compute_properties"},
                )
            ],
        )

    @staticmethod
    def validation(data: dict[str, Any]) -> ToolResultEnvelope:
        report = data.get("validation")
        if not data.get("ok") or not isinstance(report, dict):
            return ToolResultEnvelope.wrap(data)
        declaration = ValidationCompleted(
            validation_id=str(report["validation_id"]),
            status=report["status"],
            facts={
                "input_hash": report["input_hash"],
                "findings": report.get("findings", []),
                "violations": report.get("violations", []),
                "warnings": report.get("warnings", []),
                "indeterminate": report.get("indeterminate", []),
                "artifact_id": report.get("artifact_id"),
                "artifact_payload_hash": report.get("artifact_payload_hash"),
            },
            scope=report["scope"],
            input_refs=[f"input:{report['input_hash']}"],
            rule_set_version=report["rule_set_version"],
            implementation_version=report["implementation_version"],
        )
        return ToolResultEnvelope.wrap(data, [declaration])

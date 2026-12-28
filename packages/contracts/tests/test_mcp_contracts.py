from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    ArtifactCard,
    ArtifactCreatedData,
    ArtifactType,
    CompoundFilters,
    CompoundRecord,
    GetCompoundInput,
    GetCompoundOutput,
    ImportCompoundsInput,
    ImportCompoundsOutput,
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
    NumericRange,
    SchemaExporter,
    SearchCompoundsInput,
    SearchCompoundsOutput,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestMcpContracts:
    def test_error_code_enum_is_the_fixed_mcp_set(self) -> None:
        assert [code.value for code in MCPErrorCode] == [
            "INVALID_INPUT",
            "NOT_FOUND",
            "DATA_MISSING",
            "TIMEOUT",
            "UPSTREAM_UNAVAILABLE",
            "RATE_LIMITED",
            "VERSION_CONFLICT",
            "PERMISSION_DENIED",
            "UNAUTHENTICATED",
            "FORBIDDEN",
            "DOMAIN_VALIDATION_FAILED",
            "DOMAIN_INDETERMINATE",
        ]

    def test_error_envelope_shape(self) -> None:
        envelope = MCPErrorEnvelope(
            error=MCPError(
                code=MCPErrorCode.NOT_FOUND,
                message="未找到该化合物",
                retryable=False,
                details={"compound_id": "missing"},
            )
        )
        dumped = json.loads(envelope.model_dump_json())
        assert dumped == {
            "ok": False,
            "error": {
                "code": "NOT_FOUND",
                "message": "未找到该化合物",
                "retryable": False,
                "details": {"compound_id": "missing"},
            },
        }

    def test_error_envelope_rejects_unknown_code(self) -> None:
        with pytest.raises(ValidationError):
            MCPError(code="SOMETHING_ELSE", message="x")

    def test_artifact_card_envelope_and_types(self) -> None:
        assert [kind.value for kind in ArtifactType] == [
            "molecule_candidates",
            "formulation_candidates",
            "evidence_list",
            "experiment_plan",
            "experiment_planning_report",
        ]
        card = ArtifactCard(
            artifact_type=ArtifactType.MOLECULE_CANDIDATES,
            title="候选分子（3 个）",
            summary="按 HOMO 能级排序",
            payload={"candidates": [{"molecule_id": "m-1"}]},
            refs=["0190f000-0000-7000-8000-0000000000aa"],
        )
        dumped = json.loads(card.model_dump_json())
        assert dumped["schema_version"] == SCHEMA_VERSION
        assert set(dumped) == {
            "schema_version",
            "artifact_type",
            "title",
            "summary",
            "payload",
            "refs",
            "supersedes_artifact_id",
            "revision",
            "artifact_id",
            "validation",
            "validation_state",
        }
        assert dumped["artifact_type"] == "molecule_candidates"
        assert ArtifactCreatedData(
            tenant_id="0190f000-0000-7000-8000-0000000000aa",
            artifact_id="0190f000-0000-7000-8000-0000000000ab",
            artifact_type=ArtifactType.MOLECULE_CANDIDATES,
            title="修订产物",
            summary="修订",
            supersedes_artifact_id="0190f000-0000-7000-8000-0000000000aa",
            revision=2,
        ).revision == 2

    def test_search_compounds_contract_accepts_empty_result_as_success(self) -> None:
        output = SearchCompoundsOutput(
            query="不存在的化合物", items=[], total=0, summary="未找到匹配的化合物"
        )
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["items"] == []
        assert dumped["schema_version"] == SCHEMA_VERSION

    def test_search_compounds_input_validation_and_filters(self) -> None:
        parsed = SearchCompoundsInput(
            query="成膜添加剂",
            filters={"molecular_weight_min": 50, "property_ranges": {"homo_ev": {"max": -5.0}}},
            top_k=5,
        )
        assert parsed.filters is not None
        assert parsed.filters.property_ranges["homo_ev"] == NumericRange(max=-5.0)
        with pytest.raises(ValidationError):
            SearchCompoundsInput(query="")
        with pytest.raises(ValidationError):
            SearchCompoundsInput(query="x", top_k=0)
        with pytest.raises(ValidationError):
            SearchCompoundsInput(query="x", filters={"unknown": 1})

    def test_compound_record_and_get_compound_contracts(self) -> None:
        record = CompoundRecord(
            compound_id="0190f000-0000-7000-8000-0000000000aa",
            name="1,3-丙烷磺酸内酯",
            cas_number="1120-71-4",
            smiles="O=S1(=O)CCCO1",
            molecular_formula="C3H6O3S",
            molecular_weight=122.14,
            properties={"homo_ev": -6.8},
            source="seed",
        )
        output = GetCompoundOutput(compound=record, summary="1,3-丙烷磺酸内酯（CAS 1120-71-4）")
        dumped = json.loads(output.model_dump_json())
        assert dumped["ok"] is True
        assert dumped["compound"]["cas_number"] == "1120-71-4"
        assert GetCompoundInput(compound_id="abc").compound_id == "abc"
        with pytest.raises(ValidationError):
            GetCompoundInput(compound_id="")

    def test_import_compounds_contracts(self) -> None:
        request = ImportCompoundsInput(source="seed/compounds.csv")
        assert request.format is None
        output = ImportCompoundsOutput(imported=3, skipped=1, total=4, summary="导入 3 个化合物")
        assert json.loads(output.model_dump_json())["imported"] == 3

    def test_mcp_json_schema_snapshots_match(self) -> None:
        exported = SchemaExporter.export()
        for filename in (
            "artifact_card.schema.json",
            "mcp_error_envelope.schema.json",
            "compound_filters.schema.json",
            "compound_record.schema.json",
            "search_compounds_input.schema.json",
            "search_compounds_output.schema.json",
            "get_compound_input.schema.json",
            "get_compound_output.schema.json",
            "import_compounds_input.schema.json",
            "import_compounds_output.schema.json",
        ):
            assert filename in exported, f"{filename} missing from SchemaExporter"
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert exported[filename] == snapshot, f"{filename} drifted; run `make schemas`"

    def test_compound_filters_schema_forbids_unknown_keys(self) -> None:
        schema = CompoundFilters.model_json_schema()
        assert schema["additionalProperties"] is False

    def test_mcp_error_envelope_failure_builds_json_ready_envelope(self) -> None:
        envelope = MCPErrorEnvelope.failure(
            MCPErrorCode.NOT_FOUND,
            "未找到该化合物",
            details={"compound_id": "c-1"},
        )
        assert envelope == {
            "ok": False,
            "error": {
                "code": "NOT_FOUND",
                "message": "未找到该化合物",
                "retryable": False,
                "details": {"compound_id": "c-1"},
            },
        }
        assert MCPErrorEnvelope.model_validate(envelope).error.code is MCPErrorCode.NOT_FOUND

from sextans.contracts import MemoryIndexSuggestion, ToolResultEnvelope, ValidationCompleted


class TestDeclarativeToolContracts:
    def test_versioned_envelope_separates_data_and_independent_declarations(self) -> None:
        suggestion = MemoryIndexSuggestion(
            reason="保留本次确定性物性依据",
            tags=["properties", "deterministic"],
            operation={"tool_name": "compute_properties"},
        )
        result = ToolResultEnvelope.wrap({"ok": True, "answer": 42}, [suggestion])

        assert result.schema_version == "mcp.tool-result.v1"
        assert result.data == {"ok": True, "answer": 42}
        assert [event.type for event in result.declarations] == ["memory.index.suggested"]
        assert result.declarations[0].suggestion_id is None

    def test_old_synchronous_tool_data_is_an_envelope_without_declarations(self) -> None:
        legacy = {"ok": True, "summary": "旧工具保持不变", "results": []}

        wrapped = ToolResultEnvelope.wrap(legacy)

        assert wrapped.model_dump(mode="json")["data"] == legacy
        assert wrapped.declarations == []
        assert ToolResultEnvelope.legacy_data(wrapped) == legacy

    def test_validation_declaration_contains_machine_readable_facts_not_publication_authority(
        self,
    ) -> None:
        declaration = ValidationCompleted(
            validation_id="validation-1",
            status="failed",
            facts={"violations": [{"code": "mass", "rule_key": "mass-limit"}]},
            scope={"domain": "formulation", "covered": ["mass"]},
            input_refs=["raw:payload"],
            rule_set_version="rules-2026-12",
            implementation_version="formulation-1",
        )

        assert declaration.type == "domain.validation.completed"
        assert "passed" not in type(declaration).model_fields

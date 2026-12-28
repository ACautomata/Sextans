from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_PROGRAM_DOWNGRADE_CHARS,
    INTERFACE_PROGRAM_MAX_CHARS,
    INTERFACE_SCHEMA_VERSION,
    InterfaceDescriptor,
    InterfaceGeneratedData,
    InterfaceSurface,
    PresentationDecision,
    PresentationRecord,
    SchemaExporter,
    SSEEvent,
    SSEEventType,
)
from sextans.contracts import (
    GenerateInterfaceInput as InterfaceToolInput,
)
from sextans.contracts import (
    GenerateInterfaceOutput as InterfaceToolOutput,
)

VALID_PROGRAM = 'root = Col([Text("查询结果")])'


class DescriptorFactory:
    def __call__(self, **overrides: object) -> InterfaceDescriptor:
        payload: dict[str, object] = {"program": VALID_PROGRAM, **overrides}
        return InterfaceDescriptor.model_validate(payload)


descriptor = DescriptorFactory()


class TestInterfaceDescriptor:
    def test_defaults_carry_versioned_library_envelope(self) -> None:
        envelope = descriptor()
        dumped = envelope.model_dump(mode="json")
        assert dumped == {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": VALID_PROGRAM,
            "surface": "message",
            "source_tool_call_ids": [],
        }

    def test_source_annotation_round_trips_and_legacy_defaults_to_empty(self) -> None:
        annotated = descriptor(source_tool_call_ids=["call-q1", "call-q2"])
        dumped = annotated.model_dump(mode="json")
        assert dumped["source_tool_call_ids"] == ["call-q1", "call-q2"]
        restored = InterfaceDescriptor.model_validate_json(annotated.model_dump_json())
        assert restored == annotated
        legacy = InterfaceDescriptor.model_validate({"program": VALID_PROGRAM})
        assert legacy.source_tool_call_ids == []
        with pytest.raises(ValidationError):
            descriptor(source_tool_call_ids="call-q1")
        with pytest.raises(ValidationError):
            descriptor(source_tool_call_ids=["call-1", 42])

    def test_surface_defaults_to_message_and_accepts_detail_surfaces(self) -> None:
        assert descriptor().surface is InterfaceSurface.MESSAGE
        for surface in (
            "hot_note",
            "memory_index",
            "activity_timeline",
            "team_board",
            "review_detail",
            "validation_detail",
        ):
            assert descriptor(surface=surface).surface.value == surface
        # Archived descriptors without a surface stay valid and render in the message stream.
        legacy = InterfaceDescriptor.model_validate({"program": VALID_PROGRAM})
        assert legacy.surface is InterfaceSurface.MESSAGE

    def test_rejects_unknown_surface(self) -> None:
        with pytest.raises(ValidationError):
            descriptor(surface="sidebar")

    def test_rejects_unknown_fields_and_invalid_programs(self) -> None:
        with pytest.raises(ValidationError):
            descriptor(extra="x")
        with pytest.raises(ValidationError):
            descriptor(program="")
        with pytest.raises(ValidationError):
            descriptor(program="x" * (INTERFACE_PROGRAM_MAX_CHARS + 1))

    def test_program_at_size_limit_is_accepted(self) -> None:
        assert len(descriptor(program="x" * INTERFACE_PROGRAM_MAX_CHARS).program) == (
            INTERFACE_PROGRAM_MAX_CHARS
        )

    def test_program_downgrade_limit_is_below_the_hard_limit(self) -> None:
        assert 0 < INTERFACE_PROGRAM_DOWNGRADE_CHARS < INTERFACE_PROGRAM_MAX_CHARS


class TestGenerateInterfaceToolContracts:
    def test_input_wraps_one_descriptor_and_forbids_extra_keys(self) -> None:
        payload = InterfaceToolInput.model_validate({"descriptor": descriptor().model_dump()})
        assert payload.descriptor.program == VALID_PROGRAM
        with pytest.raises(ValidationError):
            InterfaceToolInput.model_validate({"descriptor": descriptor().model_dump(), "x": 1})
        with pytest.raises(ValidationError):
            InterfaceToolInput.model_validate({})

    @pytest.mark.parametrize(
        "surface",
        [
            "hot_note",
            "memory_index",
            "activity_timeline",
            "team_board",
            "review_detail",
            "validation_detail",
        ],
    )
    def test_new_input_rejects_non_message_surfaces_while_archive_parses(
        self, surface: str
    ) -> None:
        archived = descriptor(surface=surface, source_tool_call_ids=["call-1"])
        restored = InterfaceDescriptor.model_validate(archived.model_dump(mode="json"))
        assert restored.surface.value == surface
        output = InterfaceToolOutput(
            interface_id="call-1",
            descriptor=archived,
            presentation=PresentationRecord(),
        )
        output_restored = InterfaceToolOutput.model_validate(output.model_dump())
        assert output_restored.descriptor.surface.value == surface
        with pytest.raises(ValidationError):
            InterfaceToolInput.model_validate(
                {"descriptor": archived.model_dump(mode="json")}
            )

    def test_new_input_accepts_message_surface_and_default(self) -> None:
        explicit = InterfaceToolInput.model_validate(
            {"descriptor": descriptor(surface="message").model_dump()}
        )
        assert explicit.descriptor.surface is InterfaceSurface.MESSAGE
        defaulted = InterfaceToolInput.model_validate({"descriptor": {"program": VALID_PROGRAM}})
        assert defaulted.descriptor.surface is InterfaceSurface.MESSAGE

    def test_new_input_rejects_data_ref_envelope_key(self) -> None:
        raw = descriptor().model_dump()
        with pytest.raises(ValidationError):
            InterfaceToolInput.model_validate(
                {"descriptor": {**raw, "dataRef": "query_record:call-q1"}}
            )

    def test_legacy_archive_descriptor_with_free_view_program_still_parses(self) -> None:
        legacy_program = (
            'root = Col([view])\nview = HtmlView("<p>旧归档</p>", "query_record:call-q1", 240)'
        )
        archived = InterfaceDescriptor.model_validate(
            {"program": legacy_program, "surface": "hot_note"}
        )
        restored = InterfaceDescriptor.model_validate_json(archived.model_dump_json())
        assert restored == archived
        assert restored.program == legacy_program
        assert restored.surface is InterfaceSurface.HOT_NOTE
        output = InterfaceToolOutput.model_validate(
            {
                "interface_id": "iface-legacy",
                "descriptor": archived.model_dump(mode="json"),
                "presentation": {
                    "decision": "allow",
                    "reason": "历史界面描述符合当时规则",
                    "rule": "presentation_rules",
                    "code": None,
                },
            }
        )
        assert output.descriptor.program == legacy_program

    def test_output_and_event_round_trip(self) -> None:
        output = InterfaceToolOutput(
            interface_id="call-1",
            descriptor=descriptor(),
            presentation=PresentationRecord(
                decision=PresentationDecision.ALLOW,
                reason="符合受控组件与确定性要求",
                rule="presentation_rules",
            ),
        )
        dumped = output.model_dump(mode="json")
        assert dumped["ok"] is True
        assert dumped["schema_version"] == "1"
        assert InterfaceToolOutput.model_validate(dumped) == output

        event = InterfaceGeneratedData(
            tenant_id="t1",
            interface_id="call-1",
            tool_call_id="call-1",
            descriptor=descriptor(),
            decision=PresentationDecision.DOWNGRADE,
            reason="理由",
            rule="classifier",
            code=None,
        )
        restored = InterfaceGeneratedData.model_validate_json(event.model_dump_json())
        assert restored.decision is PresentationDecision.DOWNGRADE
        assert restored.descriptor.program == VALID_PROGRAM

    def test_event_rejects_unknown_decision(self) -> None:
        with pytest.raises(ValidationError):
            InterfaceGeneratedData(
                tenant_id="t1",
                interface_id="call-1",
                tool_call_id="call-1",
                descriptor=descriptor(),
                decision="blocked",
            )

    def test_presentation_audit_fields_round_trip_and_default_for_legacy(self) -> None:
        legacy = PresentationRecord.model_validate(
            {"decision": "allow", "reason": "符合要求", "rule": "presentation_rules", "code": None}
        )
        assert legacy.rule_tier == ""
        assert legacy.rules_version == ""
        assert legacy.rules_source == ""
        assert legacy.source_tool_call_ids == []
        assert legacy.source == ""
        assert legacy.classifier is None

        enriched = PresentationRecord(
            decision=PresentationDecision.DENY,
            reason="界面数值与来源查询记录不一致",
            rule="presentation_classifier",
            code=None,
            rule_tier="hard_deny",
            rules_version="sextans-presentation-rules-2026-12-28.v1",
            rules_source="services/agent-runtime/config/presentation_rules.json",
            source_tool_call_ids=["call-q1"],
            source="classifier",
            classifier="presentation-model",
        )
        restored = PresentationRecord.model_validate_json(enriched.model_dump_json())
        assert restored == enriched
        assert restored.source_tool_call_ids == ["call-q1"]

        event = InterfaceGeneratedData(
            tenant_id="t1",
            interface_id="call-1",
            tool_call_id="call-1",
            descriptor=descriptor(source_tool_call_ids=["call-q1"]),
            decision=PresentationDecision.DENY,
            reason="界面数值与来源查询记录不一致",
            rule="presentation_classifier",
            code=None,
            rule_tier="hard_deny",
            rules_version="sextans-presentation-rules-2026-12-28.v1",
            rules_source="services/agent-runtime/config/presentation_rules.json",
            source_tool_call_ids=["call-q1"],
            source="classifier",
            classifier="presentation-model",
        )
        restored_event = InterfaceGeneratedData.model_validate_json(event.model_dump_json())
        assert restored_event == event
        assert restored_event.descriptor.source_tool_call_ids == ["call-q1"]
        assert restored_event.rules_source.endswith("presentation_rules.json")


class TestInterfaceGeneratedEvent:
    def test_sse_event_accepts_interface_generated_type(self) -> None:
        assert SSEEventType.INTERFACE_GENERATED.value == "interface.generated"
        event = SSEEvent.model_validate(
            {
                "id": "1-0",
                "type": "interface.generated",
                "session_id": "s1",
                "created_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
                "data": {
                    "tenant_id": "t1",
                    "interface_id": "call-1",
                    "tool_call_id": "call-1",
                    "descriptor": descriptor().model_dump(mode="json"),
                    "decision": "allow",
                    "reason": "理由",
                    "rule": "presentation_rules",
                },
            }
        )
        assert event.type is SSEEventType.INTERFACE_GENERATED

    def test_schema_exporter_covers_interface_contracts(self) -> None:
        exported = SchemaExporter.export()
        assert {
            "interface_descriptor.schema.json",
            "presentation_record.schema.json",
            "generate_interface_input.schema.json",
            "generate_interface_output.schema.json",
            "interface_generated_data.schema.json",
        } <= set(exported)
        assert exported["interface_descriptor.schema.json"]["additionalProperties"] is False

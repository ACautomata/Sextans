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
        }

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

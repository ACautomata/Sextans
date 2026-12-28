"""Versioned interface-description envelope and presentation decision contracts.

The wire model for generative interfaces: the main assistant calls the
``generate_interface`` tool with one :class:`InterfaceDescriptor`; the review
gate records a :class:`PresentationRecord`; the runtime emits an
``interface.generated`` event carrying :class:`InterfaceGeneratedData`.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sextans.contracts.version import SCHEMA_VERSION

INTERFACE_SCHEMA_VERSION = "sextans.interface.v1"
INTERFACE_KIND = "openui_lang"
INTERFACE_LIBRARY = "@openuidev/intelligent-ui-library"
INTERFACE_LIBRARY_VERSION = "0.0.7"
INTERFACE_PROGRAM_MAX_CHARS = 12000
# Programs longer than this soft limit still pass deterministic rules but the
# presentation gate downgrades them to plain text to keep rendering reliable.
INTERFACE_PROGRAM_DOWNGRADE_CHARS = 8000
INTERFACE_TOOL_NAME = "generate_interface"


class PresentationDecision(StrEnum):
    ALLOW = "allow"
    DOWNGRADE = "downgrade"
    DENY = "deny"


class InterfaceSurface(StrEnum):
    """Where a generated interface is displayed; non-message surfaces show details only."""

    MESSAGE = "message"
    HOT_NOTE = "hot_note"
    MEMORY_INDEX = "memory_index"
    ACTIVITY_TIMELINE = "activity_timeline"
    TEAM_BOARD = "team_board"
    REVIEW_DETAIL = "review_detail"
    VALIDATION_DETAIL = "validation_detail"


class InterfaceDescriptor(BaseModel):
    """One generated interface program wrapped in a versioned envelope."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default=INTERFACE_SCHEMA_VERSION, min_length=1, max_length=64)
    kind: str = Field(default=INTERFACE_KIND, min_length=1, max_length=64)
    library: str = Field(default=INTERFACE_LIBRARY, min_length=1, max_length=128)
    library_version: str = Field(default=INTERFACE_LIBRARY_VERSION, min_length=1, max_length=32)
    program: str = Field(min_length=1, max_length=INTERFACE_PROGRAM_MAX_CHARS)
    # Deprecated for new interfaces; retained so archived detail-surface records parse.
    surface: InterfaceSurface = InterfaceSurface.MESSAGE
    # Source query-record tool_call_id annotations used by presentation review for
    # read-only archive comparison; never injected into the interface as data.
    # Defaulted to [] so archived descriptors without annotations still parse.
    source_tool_call_ids: list[str] = Field(default_factory=list)


class GenerateInterfaceInput(BaseModel):
    """Arguments of the ``generate_interface`` tool call (new interfaces only)."""

    model_config = ConfigDict(extra="forbid")

    descriptor: InterfaceDescriptor

    @field_validator("descriptor")
    @classmethod
    def _message_surface_only(cls, value: InterfaceDescriptor) -> InterfaceDescriptor:
        if value.surface is not InterfaceSurface.MESSAGE:
            raise ValueError("generated interfaces only support the message surface")
        return value


class PresentationRecord(BaseModel):
    """One presentation decision written to audit records and event payloads."""

    model_config = ConfigDict(extra="forbid")

    decision: PresentationDecision = PresentationDecision.ALLOW
    reason: str = ""
    rule: str = ""
    code: str | None = None
    rule_tier: str = ""
    rules_version: str = ""
    rules_source: str = ""
    source_tool_call_ids: list[str] = Field(default_factory=list)
    source: str = ""
    classifier: str | None = None


class GenerateInterfaceOutput(BaseModel):
    """Successful tool result; the review gate attaches the presentation record."""

    model_config = ConfigDict(extra="forbid")

    ok: bool = True
    interface_id: str
    schema_version: str = SCHEMA_VERSION
    descriptor: InterfaceDescriptor
    presentation: PresentationRecord


class InterfaceGeneratedData(BaseModel):
    """Payload of the ``interface.generated`` SSE event."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    interface_id: str
    tool_call_id: str
    descriptor: InterfaceDescriptor
    decision: PresentationDecision = PresentationDecision.ALLOW
    reason: str = ""
    rule: str = ""
    code: str | None = None
    rule_tier: str = ""
    rules_version: str = ""
    rules_source: str = ""
    source_tool_call_ids: list[str] = Field(default_factory=list)
    source: str = ""
    classifier: str | None = None

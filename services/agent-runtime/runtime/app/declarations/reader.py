from __future__ import annotations

from typing import Any

from sextans.contracts import ToolResultEnvelope


class ToolResultEnvelopeReader:
    """Reads the opt-in envelope without changing legacy tool results."""

    def read(self, payload: Any) -> ToolResultEnvelope | None:
        if not isinstance(payload, dict) or payload.get("schema_version") != "mcp.tool-result.v1":
            return None
        clean = dict(payload)
        declarations = []
        for value in clean.get("declarations", []):
            if isinstance(value, dict):
                value = {
                    key: item
                    for key, item in value.items()
                    if key
                    not in {
                        "tenant_id",
                        "user_id",
                        "research_task_id",
                        "session_id",
                        "actor",
                        "actor_id",
                        "actor_kind",
                        "causal_id",
                        "correlation_id",
                        "event_id",
                        "raw_record_refs",
                    }
                }
            declarations.append(value)
        clean["declarations"] = declarations
        return ToolResultEnvelope.model_validate(clean)


ToolResultReader = ToolResultEnvelopeReader()

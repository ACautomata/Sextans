from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from sextans.contracts import SCHEMA_VERSION, GenerateInterfaceInput

from runtime.app.tools import ToolContext


class GenerateInterfaceTool:
    """Local tool that validates the descriptor envelope and returns the interface payload.

    Presentation decides whether the program renders; this tool only echoes the
    already-reviewed descriptor so the runner can archive and emit it.
    """

    name = "generate_interface"

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        try:
            payload = GenerateInterfaceInput.model_validate(args)
        except ValidationError:
            return {
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENTS",
                    "message": "界面描述格式无效",
                    "retryable": False,
                },
            }
        return {
            "ok": True,
            "interface_id": context.tool_call_id,
            "schema_version": SCHEMA_VERSION,
            "descriptor": payload.descriptor.model_dump(mode="json"),
        }

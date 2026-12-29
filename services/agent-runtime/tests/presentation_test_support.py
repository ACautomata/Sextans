from __future__ import annotations

from runtime.app.presentation.model import (
    PresentationContext,
    SourceToolResult,
)


class StaticSourceToolResultReader:
    """Test double returning configured archived source results without I/O."""

    def __init__(
        self,
        records: dict[str, SourceToolResult] | None = None,
        *,
        allow_default: bool = True,
    ) -> None:
        self._records = dict(records or {})
        self._allow_default = allow_default
        self.calls: list[tuple[str, PresentationContext]] = []

    async def read(self, tool_call_id: str, context: PresentationContext) -> SourceToolResult:
        self.calls.append((tool_call_id, context))
        configured = self._records.get(tool_call_id)
        if configured is not None:
            return configured
        if self._allow_default:
            return SourceToolResult(
                tool_call_id=tool_call_id,
                tool_name="search_compounds",
                found=True,
                complete=True,
                truncated=False,
                output={"ok": True, "items": []},
            )
        return SourceToolResult(tool_call_id=tool_call_id, found=False, complete=False)


class FailingSourceToolResultReader:
    async def read(self, tool_call_id: str, context: PresentationContext) -> SourceToolResult:
        raise RuntimeError("archive read failed")

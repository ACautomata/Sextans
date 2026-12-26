from __future__ import annotations

from typing import Any

from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools.base import ToolResult
from sextans.contracts import ToolResultEnvelope


class DeclarativeToolResultMiddleware:
    """Keeps legacy structured_content and puts declarations in MCP _meta.sextans."""

    async def __call__(self, context: MiddlewareContext, call_next) -> Any:
        return await self.on_call_tool(context, call_next)

    async def on_call_tool(self, context: MiddlewareContext, call_next) -> Any:
        result = await call_next(context)
        if not isinstance(result, ToolResult) or not isinstance(result.structured_content, dict):
            return result
        try:
            envelope = ToolResultEnvelope.wrap(result.structured_content)
        except ValueError:
            return result
        if not envelope.declarations:
            return result
        return result.model_copy(
            update={
                "structured_content": envelope.data,
                "meta": {
                    **(result.meta or {}),
                    "sextans": envelope.model_dump(mode="json"),
                },
            }
        )

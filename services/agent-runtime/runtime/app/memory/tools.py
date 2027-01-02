from __future__ import annotations

from typing import Any

from runtime.app.memory.runtime_memory import RuntimeMemory
from runtime.app.tools import ToolContext


class MemorySearchTool:
    def __init__(self, memory: RuntimeMemory) -> None:
        self._memory = memory

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await self._memory.search(context, args)


class MemoryReadTool:
    def __init__(self, memory: RuntimeMemory) -> None:
        self._memory = memory

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await self._memory.read(context, args)


class MemoryQueryTool:
    def __init__(self, memory: RuntimeMemory) -> None:
        self._memory = memory

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await self._memory.query(context, args)


class MemoryWriteTool:
    def __init__(self, memory: RuntimeMemory) -> None:
        self._memory = memory

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await self._memory.write(context, args)


class MemoryForgetTool:
    def __init__(self, memory: RuntimeMemory) -> None:
        self._memory = memory

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await self._memory.forget(context, args)

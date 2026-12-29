from __future__ import annotations

from typing import Protocol

from runtime.app.sandbox.model import CommandLimits, CommandResult


class SandboxProvider(Protocol):
    """Inner port for hardened draft sandbox execution and workspace file access.

    Only inner dataclasses cross this boundary. Implementations live in outer
    adapters (microsandbox microVM or gVisor runsc) selected at composition root.
    """

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult: ...

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None: ...

    async def read_file(self, workspace_id: str, path: str) -> bytes: ...

    async def destroy_workspace(self, workspace_id: str) -> None: ...

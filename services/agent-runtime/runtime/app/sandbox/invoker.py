from __future__ import annotations

from typing import Any

from runtime.app.sandbox.model import SandboxScope
from runtime.app.sandbox.use_case import DraftSandboxService
from runtime.app.tools import ToolContext

ALLOWED_ARGUMENTS = frozenset({"command", "timeout", "run_in_background"})


class SandboxBashInvoker:
    """Built-in Bash draft smoke invoker backed by DraftSandboxService.

    Exposes timeout_seconds = 126s so ToolCallRunner's outer wait_for never
    preempts the sandbox's own 120s foreground kill plus output collection.
    Always returns a bare business dict (exploratory=True, kind='draft_smoke'),
    never a 'pending' handle or MCP envelope.
    """

    def __init__(
        self,
        service: DraftSandboxService,
        timeout_seconds: float = 126.0,
    ) -> None:
        self._service = service
        self._timeout_seconds = float(timeout_seconds)

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    async def invoke(
        self, args: dict[str, Any], context: ToolContext
    ) -> dict[str, Any]:
        if not isinstance(args, dict) or any(key not in ALLOWED_ARGUMENTS for key in args):
            return self._invalid_input()
        command = args.get("command")
        timeout = args.get("timeout")
        background = args.get("run_in_background", False)
        scope = SandboxScope(
            tenant_id=str(context.tenant_id),
            session_id=str(context.session_id),
            actor_kind=str(context.actor_kind or "main_assistant"),
            actor_id=str(context.actor_id or "main"),
            execution_id=context.execution_id,
        )
        try:
            return await self._service.run_command(
                scope,
                command,  # type: ignore[arg-type]
                timeout=timeout,  # type: ignore[arg-type]
                run_in_background=background,  # type: ignore[arg-type]
            )
        except (ValueError, TypeError):
            return self._invalid_input()

    @staticmethod
    def _invalid_input() -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": "INVALID_INPUT",
                "message": "草稿试跑参数无效，请检查命令内容、超时范围与运行方式后重试",
                "retryable": False,
            },
        }

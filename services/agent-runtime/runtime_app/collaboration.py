from __future__ import annotations

from sextans_contracts import (
    RuntimeMessage,
    RuntimeRunRequest,
    TeammateRunRequest,
)


class TeammateRunRequestFactory:
    @staticmethod
    def runtime(request: TeammateRunRequest) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=request.research_task_id,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            session_kind="research_task",
            message=RuntimeMessage(
                id=request.teammate_id,
                seq=1,
                content=[{"type": "text", "text": request.task}],
            ),
            request_id=request.request_id,
            role=request.role,
            run_id=request.run_id,
            execution_id=f"teammate:{request.teammate_id}",
            actor_kind="teammate",
            actor_id=request.actor_id,
            allowed_tools=[*request.tools, "suggest_teammate"],
            context_refs=request.context_refs,
            max_tool_calls=request.budget.max_tool_calls,
        )


class TeammateRunCoordinator:
    """Delegates an independent execution thread; it never becomes a nested graph call."""

    def __init__(self, orchestrator) -> None:
        self._orchestrator = orchestrator

    async def execute(self, request: TeammateRunRequest) -> None:
        await self._orchestrator.run(TeammateRunRequestFactory.runtime(request), request.run_id)

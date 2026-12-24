from __future__ import annotations

from uuid import UUID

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
                id=(
                    request.mailbox_messages[-1].id
                    if request.mailbox_messages
                    else request.team_task_id or request.teammate_id
                ),
                seq=1,
                content=[{"type": "text", "text": TeammateRunRequestFactory.prompt(request)}],
            ),
            request_id=request.request_id,
            role=request.role,
            run_id=request.run_id,
            execution_id=f"teammate:{request.teammate_id}",
            team_task_id=request.team_task_id,
            actor_kind="teammate",
            actor_id=request.actor_id,
            allowed_tools=[
                *request.tools,
                "suggest_teammate",
                "create_team_task",
                "update_team_task",
                "send_team_message",
                "list_team_tasks",
            ],
            context_refs=request.context_refs,
            max_tool_calls=request.budget.max_tool_calls,
        )

    @staticmethod
    def prompt(request: TeammateRunRequest) -> str:
        messages = "\n".join(
            f"来自 {message.sender_actor_id}：{message.content}"
            for message in request.mailbox_messages
        )
        return request.task + ("\n\n待处理定向消息：\n" + messages if messages else "")


class TeammateRunCoordinator:
    """Delegates an independent execution thread; it never becomes a nested graph call."""

    def __init__(self, orchestrator) -> None:
        self._orchestrator = orchestrator

    @property
    def runner(self):
        """The independent actor's checkpoint and resume boundary."""
        return self._orchestrator

    async def execute(self, request: TeammateRunRequest) -> None:
        await self._orchestrator.run(TeammateRunRequestFactory.runtime(request), request.run_id)


class ActorCheckpointGateway:
    """Select the durable execution thread that owns an asynchronous operation."""

    def __init__(self, application) -> None:
        self._application = application

    async def checkpoint_for(self, session_id: UUID, execution_id: str | None = None) -> object:
        if execution_id is not None:
            teammates = self._application._teammates
            if teammates is not None:
                return await teammates.runner.checkpoint_for(session_id, execution_id)
        return await self._application._orchestrator.checkpoint_for(session_id)

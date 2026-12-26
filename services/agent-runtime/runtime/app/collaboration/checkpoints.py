from __future__ import annotations

from uuid import UUID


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

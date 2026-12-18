from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


class RunRegistry:
    """Tracks in-flight run tasks per session so an active run can be cancelled."""

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[None]] = set()
        self._active: dict[str, tuple[str, asyncio.Task[None]]] = {}

    def start(
        self, session_id: str, run_id: str, coro: Coroutine[Any, Any, None]
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        self._active[session_id] = (run_id, task)
        task.add_done_callback(lambda finished: self._forget(session_id, run_id, finished))
        return task

    def _forget(self, session_id: str, run_id: str, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        active = self._active.get(session_id)
        if active is not None and active[0] == run_id:
            self._active.pop(session_id, None)

    def active_run_id(self, session_id: str) -> str | None:
        active = self._active.get(session_id)
        if active is None or active[1].done():
            return None
        return active[0]

    async def cancel(self, session_id: str, run_id: str | None = None) -> bool:
        active = self._active.get(session_id)
        if active is None:
            return False
        active_run_id, task = active
        if task.done():
            return False
        if run_id is not None and active_run_id != run_id:
            return False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def aclose(self) -> None:
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

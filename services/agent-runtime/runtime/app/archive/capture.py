from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any
from uuid import UUID

from runtime.app.archive.model import (
    ArchiveActor,
    ArchiveAppendResult,
    ArchiveDraft,
    ArchiveUnavailable,
)
from runtime.app.archive.repository import ArchiveRecorder


class ArchiveCapture:
    """Fail-closed recording outside ReAct business decisions and tool side effects."""

    def __init__(
        self,
        recorder: ArchiveRecorder | None,
        *,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.02,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._recorder = recorder
        self._max_retries = max_retries
        self._retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep or asyncio.sleep
        self._latest: dict[tuple[str, str], UUID] = {}

    def actor_for(self, state: Any) -> ArchiveActor:
        return ArchiveActor(
            tenant_id=str(state.get("tenant_id", "")),
            user_id=str(state.get("user_id", "")),
            session_id=str(state.get("session_id", "")),
            run_id=str(state.get("run_id") or state.get("request_id", "")),
            role=str(state.get("role") or "member"),
            kind=str(state.get("actor_kind") or "main_assistant"),
            id=str(state.get("actor_id") or "main"),
        )

    async def append(
        self,
        state: Any,
        kind: str,
        payload: Any,
        *,
        correlation_id: str | None = None,
        references: Sequence[UUID] = (),
        record_id: UUID | None = None,
    ) -> ArchiveAppendResult | None:
        if self._recorder is None:
            return None
        draft = ArchiveDraft.create(
            actor=self.actor_for(state),
            kind=kind,
            payload=payload,
            correlation_id=correlation_id or str(state.get("request_id", "")),
            references=tuple(references),
        )
        if record_id is not None:
            draft = replace(draft, id=record_id)
        for attempt in range(self._max_retries + 1):
            try:
                result = await self._recorder.append(draft)
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt >= self._max_retries:
                    raise ArchiveUnavailable("raw archive persist failed") from exc
                await self._sleep(self._retry_backoff_seconds * (2**attempt))
        return None

    async def ensure_messages(self, state: Any) -> None:
        for message in state["messages"]:
            key = self._reference_key(state, message)
            if key is None or isinstance(self._latest.get(key), UUID):
                continue
            kind = "user.input" if message.type == "human" else "message.input"
            if message.type == "tool":
                kind = "tool.result"
            elif message.type == "ai":
                kind = "model.response"
            result = await self.append(state, kind, {"message": message.model_dump(mode="json")})
            if result is not None:
                self.bind_message(state, message, result.record_id)

    @staticmethod
    def message_key(message: Any) -> str | None:
        if getattr(message, "type", None) == "tool":
            return f"archive-tool:{message.tool_call_id}"
        message_id = getattr(message, "id", None)
        return f"archive-message:{message_id}" if message_id else None

    def _reference_key(self, state: Any, message: Any) -> tuple[str, str] | None:
        key = self.message_key(message)
        if key is None:
            return None
        return (str(state.get("session_id", "")), key)

    def bind_message(self, state: Any, message: Any, record_id: UUID) -> None:
        key = self._reference_key(state, message)
        if key is not None:
            self._latest[key] = record_id
            message.additional_kwargs["raw_record_id"] = str(record_id)

    async def list_records(self, session_id: UUID):
        if self._recorder is None:
            return []
        method = getattr(self._recorder, "list_records", None)
        if method is None:
            return []
        return await method(session_id)

    def reference_for_message(self, state: Any, message: Any) -> UUID | None:
        key = self._reference_key(state, message)
        result = self._latest.get(key) if key else None
        return result if isinstance(result, UUID) else None

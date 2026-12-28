from __future__ import annotations

from typing import Any

from sextans.contracts import ManualCompactRequest, ManualCompactResponse

from runtime.app.compaction.model import (
    CompactionSessionNotFound,
    CompactionTargetNotFound,
    ContextProjection,
)
from runtime.app.compaction.ports import (
    CompactionPromptSource,
    ManualCheckpointReader,
    PromptCompactor,
    SessionExistenceLookup,
)


class ManualCompactionService:
    """Manual compaction entry orchestration reusing ContextCompactor's shared path."""

    def __init__(
        self,
        *,
        compactor: PromptCompactor,
        checkpoints: ManualCheckpointReader,
        prompts: CompactionPromptSource,
        sessions: SessionExistenceLookup,
    ) -> None:
        self._compactor = compactor
        self._checkpoints = checkpoints
        self._prompts = prompts
        self._sessions = sessions

    async def execute(self, request: ManualCompactRequest) -> ManualCompactResponse:
        if not await self._sessions.exists(request.session_id, request.tenant_id):
            raise CompactionSessionNotFound(str(request.session_id))
        thread_id = request.target_thread_id
        snapshot = await self._checkpoints.checkpoint_for(
            request.session_id, execution_id=thread_id
        )
        values: dict[str, Any] = dict(getattr(snapshot, "values", None) or {})
        if not values.get("messages"):
            if thread_id == str(request.session_id):
                return ManualCompactResponse(
                    compacted=False,
                    thread_id=thread_id,
                    actor_kind="main_assistant",
                    actor_id="main",
                    focus=request.focus,
                )
            raise CompactionTargetNotFound(thread_id)
        self._verify_thread_scope(values, request)
        values.setdefault("tenant_id", str(request.tenant_id))
        values.setdefault("user_id", str(request.user_id))
        schemas = self._prompts.schemas_for(values)
        hot_note_section = await self._prompts.hot_note_section(values)
        system_prompt = self._prompts.system_block(values, hot_note_section)
        view = await self._compactor.view_for(
            values,
            system_prompt,
            schemas,
            thread_id=thread_id,
            trigger_source="manual",
            focus=request.focus,
        )
        actor_kind = str(values.get("actor_kind") or "main_assistant")
        actor_id = str(values.get("actor_id") or "main")
        if view is None:
            return ManualCompactResponse(
                compacted=False,
                thread_id=thread_id,
                actor_kind=actor_kind,
                actor_id=actor_id,
                focus=request.focus,
                fallback_view="deterministic_trim",
            )
        projection: ContextProjection = view.projection
        return ManualCompactResponse(
            compacted=view.compacted_now,
            projection_id=projection.projection_id,
            content_hash=projection.content_hash,
            from_seq=projection.from_seq,
            to_seq=projection.to_seq,
            tail_start_message_id=projection.tail_start_message_id,
            focus=request.focus,
            thread_id=thread_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            fallback_view=None if view.compacted_now else view.fallback_view,
            algorithm_version=projection.algorithm_version,
        )

    @staticmethod
    def _verify_thread_scope(
        values: dict[str, Any], request: ManualCompactRequest
    ) -> None:
        session_raw = values.get("session_id")
        if session_raw is not None and str(session_raw) != str(request.session_id):
            raise CompactionSessionNotFound(str(request.session_id))
        tenant_raw = values.get("tenant_id")
        if tenant_raw is not None and str(tenant_raw) != str(request.tenant_id):
            raise CompactionSessionNotFound(str(request.session_id))
        if request.teammate_id is not None and values.get("actor_kind") != "teammate":
            raise CompactionTargetNotFound(str(request.teammate_id))

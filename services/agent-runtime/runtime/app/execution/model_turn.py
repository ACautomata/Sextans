from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import SystemMessage

from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.context import ContextBudget, ContextWindow
from runtime.app.execution.ports import TrajectoryRecorder
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


class PromptComposer:
    """Builds the prompt, tool schemas and bounded context window for one model call."""

    def __init__(
        self,
        skills: SkillRegistry,
        catalog: ToolCatalog,
        skill_tools: SkillActivationCommands,
        context_budget: ContextBudget,
        interface_prompt: str = "",
    ) -> None:
        self._prompt = AgentPromptBuilder(skills, interface_prompt)
        self._catalog = catalog
        self._skill_tools = skill_tools
        self._context = context_budget

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [*self._catalog.tool_schemas(), *self._skill_tools.tool_schemas()]

    def schemas_for(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        allowed = state.get("allowed_tools")
        schemas = self.tool_schemas()
        if allowed is None:
            return schemas
        permitted = {*allowed, "suggest_teammate"}
        return [schema for schema in schemas if schema["name"] in permitted]

    def window_for(self, state: dict[str, Any], schemas: list[dict[str, Any]]) -> ContextWindow:
        extra_tokens = self._context.estimate_text(
            json.dumps(schemas, ensure_ascii=False, default=str)
        )
        window = self._context.fit(
            self._prompt.build(state), state["messages"], extra_tokens=extra_tokens
        )
        if window.dropped_messages or window.truncated_messages:
            session_id = str(state.get("session_id", ""))
            logger.info(
                "context window trimmed conversation history for session %s",
                session_id,
                extra={
                    "session_id": session_id,
                    "dropped_messages": window.dropped_messages,
                    "truncated_messages": window.truncated_messages,
                },
            )
        return window

    def truncate_tool_output(
        self, payload: Any, *, tool: str, pinned: dict[str, Any] | None = None
    ) -> str:
        return self._context.truncate_tool_output(payload, tool=tool, pinned=pinned)


class AgentModelCall:
    """Builds one model request and durably records the interaction around the call."""

    def __init__(
        self,
        llm: BaseChatModel,
        prompts: PromptComposer,
        trajectory: TrajectoryRecorder,
    ) -> None:
        self._llm = llm
        self._prompts = prompts
        self._trajectory = trajectory

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        schemas = self._prompts.schemas_for(state)
        llm = self._llm.bind_tools(schemas)
        window = self._prompts.window_for(state, schemas)
        prompt = SystemMessage(content=window.system_prompt)
        await self._trajectory.ensure_messages(state)
        trim_references: list[UUID] = []
        trim_details: list[dict[str, Any]] = []
        for message in state["messages"]:
            sent = next(
                (candidate for candidate in window.messages if candidate.id == message.id), None
            )
            if sent is not None and sent.content == message.content:
                continue
            reference = self._trajectory.reference_for_message(state, message)
            if reference is None:
                raise ArchiveUnavailable("trimmed message has no permanent raw record")
            trim_references.append(reference)
            trim_details.append(
                {
                    "record_id": str(reference),
                    "message_id": message.id,
                    "omitted": sent is None,
                    "truncated": sent is not None,
                    "original_chars": len(str(message.content)),
                }
            )
        if window.dropped_messages or window.truncated_messages:
            await self._trajectory.append(
                state,
                "context.trimmed",
                {
                    "dropped_messages": window.dropped_messages,
                    "truncated_messages": window.truncated_messages,
                    "prompt_trimmed": True,
                    "raw_records_retained": True,
                    "omitted_records": trim_details,
                    "omitted_record_ids": [str(ref) for ref in trim_references],
                },
                references=trim_references,
            )
        await self._trajectory.append(
            state,
            "model.request",
            {
                "messages": [
                    message.model_dump(mode="json") for message in [prompt, *window.messages]
                ],
                "tools": schemas,
                "prompt_trimmed": bool(window.dropped_messages or window.truncated_messages),
                "context_trim_record_ids": [str(ref) for ref in trim_references],
            },
            references=trim_references,
        )
        drain = getattr(llm, "drain_observed_interactions", None)
        if drain is not None:
            drain()
        try:
            response = await llm.ainvoke([prompt, *window.messages])
        except Exception as exc:
            observations = drain() if drain is not None else ()
            for interaction in observations:
                await self._trajectory.append(
                    state, "model.interaction", self.interaction_payload(interaction)
                )
            await self._trajectory.append(
                state, "model.error", {"type": type(exc).__name__, "message": str(exc)}
            )
            raise
        observations = drain() if drain is not None else getattr(llm, "observed_interactions", ())
        for interaction in observations:
            await self._trajectory.append(
                state, "model.interaction", self.interaction_payload(interaction)
            )
        response_payload = response.model_dump(mode="json")
        response_payload["message_id"] = response.id
        archived_response = await self._trajectory.append(
            state, "model.response", response_payload
        )
        if archived_response is None:
            raise ArchiveUnavailable("model response archive barrier is not configured")
        self._trajectory.bind_message(state, response, archived_response.record_id)
        return {"messages": [response]}

    @staticmethod
    def interaction_payload(interaction: Any) -> dict[str, Any]:
        if hasattr(interaction, "to_payload"):
            return {"raw": interaction.to_payload()}
        if isinstance(interaction, dict):
            if "phase" in interaction and "raw" in interaction:
                return {"raw": interaction}
            return interaction
        if hasattr(interaction, "phase") and hasattr(interaction, "raw"):
            return {
                "raw": {
                    "phase": interaction.phase,
                    "raw": interaction.raw,
                    "attempt": getattr(interaction, "attempt", 1),
                    "model": getattr(interaction, "model", None),
                }
            }
        return {"raw": interaction}

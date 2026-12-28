from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.context_assembly import PromptAssembler
from runtime.app.execution.ports import TrajectoryRecorder


class AgentModelCall:
    """Builds one model request and durably records the interaction around the call."""

    def __init__(
        self,
        llm: BaseChatModel,
        assembly: PromptAssembler,
        trajectory: TrajectoryRecorder,
    ) -> None:
        self._llm = llm
        self._assembly = assembly
        self._trajectory = trajectory

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        schemas = self._assembly.schemas_for(state)
        llm = self._llm.bind_tools(schemas)
        assembly = await self._assembly.assemble(state, schemas)
        if assembly.prompt_trimmed:
            await self._trajectory.append(
                state,
                "context.trimmed",
                assembly.trimmed_payload(),
                references=assembly.trim_references,
            )
        await self._trajectory.append(
            state,
            "model.request",
            assembly.request_payload(schemas),
            references=assembly.trim_references,
        )
        drain = getattr(llm, "drain_observed_interactions", None)
        if drain is not None:
            drain()
        try:
            response = await llm.ainvoke(assembly.input_messages)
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

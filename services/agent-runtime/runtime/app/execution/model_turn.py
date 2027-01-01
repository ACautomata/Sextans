from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage

from runtime.app.archive.model import ArchiveUnavailable
from runtime.app.context_assembly import PromptAssembler
from runtime.app.execution.ports import OverflowDetector, TrajectoryRecorder
from runtime.app.goal_budget import GoalAccount, current_account


class AgentModelCall:
    """Builds one model request and durably records the interaction around the call."""

    def __init__(
        self,
        llm: BaseChatModel,
        assembly: PromptAssembler,
        trajectory: TrajectoryRecorder,
        *,
        overflow_policy: OverflowDetector,
    ) -> None:
        self._llm = llm
        self._assembly = assembly
        self._trajectory = trajectory
        self._overflow_policy = overflow_policy

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        account = current_account.get()
        answer_only = account and account.answer_only
        schemas = [] if answer_only else self._assembly.schemas_for(state)
        llm = self._llm.bind_tools(schemas)
        max_attempts = 2 if self._assembly.has_compaction and not answer_only else 1
        drain = getattr(llm, "drain_observed_interactions", None)
        for attempt_index in range(max_attempts):
            await GoalAccount.refresh(state.get("goal"), for_model=True)
            if attempt_index == 0:
                assembly = await self._assembly.assemble(state, schemas)
            else:
                assembly = await self._assembly.assemble(
                    state, schemas, force_compaction=True
                )
            if answer_only:
                assembly.input_messages.insert(0, SystemMessage(
                    content="自主目标因预算暂停。仅根据已有信息回答用户的问题，不再执行任务或调用工具。"
                ))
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
                if (
                    attempt_index + 1 < max_attempts
                    and self._overflow_policy.is_context_overflow(exc)
                ):
                    continue
                raise
            break
        assert response is not None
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
        if answer_only and response.tool_calls:
            response = AIMessage(content="自主目标因预算暂停，现有信息不足以回答，未继续调用工具。")
        return {"messages": [response], "goal": state.get("goal")}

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

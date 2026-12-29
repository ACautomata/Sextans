from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sextans.contracts import (
    ActorKind,
    InterruptAction,
    InterruptResolvedData,
    ReviewDecision,
    ReviewDecisionData,
    ReviewMode,
    SSEEventType,
)

from runtime.app.execution.emitter import SessionEventEmitter
from runtime.app.execution.interface_review import InterfacePresentationReview
from runtime.app.execution.ports import TrajectoryRecorder
from runtime.app.gate.model import GateReviewItem, PendingGate
from runtime.app.presentation import PresentationContext, PresentationTranscriptBuilder
from runtime.app.presentation.retry import PresentationDenialCounter
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.ports import FormalSolveRecordSource, TeamTaskReviewSource
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog


class ReviewJournal:
    """Durably records review decisions and human-gate resolutions outside the loop."""

    def __init__(self, trajectory: TrajectoryRecorder, emitter: SessionEventEmitter) -> None:
        self._trajectory = trajectory
        self._emitter = emitter

    async def record_decision(
        self,
        state: dict[str, Any],
        event: ReviewDecisionData,
        *,
        code: str | None = None,
        presentation: dict[str, Any] | None = None,
    ) -> None:
        payload = event.model_dump(mode="json")
        audit = {**payload, "code": code}
        if presentation is not None:
            audit["presentation"] = presentation
        await self._trajectory.append(
            state, "review.decided", audit, correlation_id=event.tool_call_id
        )
        await self._emitter.emit(state, SSEEventType.REVIEW_DECIDED, payload)

    async def record_resolution(
        self,
        state: dict[str, Any],
        interrupt_id: str,
        action: InterruptAction,
        decisions: list[ReviewDecisionData],
    ) -> None:
        payload = InterruptResolvedData(
            tenant_id=str(state.get("tenant_id", "")),
            interrupt_id=interrupt_id,
            action=action,
            decisions=decisions,
        ).model_dump(mode="json")
        await self._trajectory.append(
            state, "interrupt.resolved", payload, correlation_id=interrupt_id
        )
        await self._emitter.emit(state, SSEEventType.INTERRUPT_RESOLVED, payload)


class ReviewCoordinator:
    """Reviews model tool calls and resolves human approval gates for one turn."""

    def __init__(
        self,
        policy: ReviewPolicy,
        catalog: ToolCatalog,
        skill_tools: SkillActivationCommands,
        journal: ReviewJournal,
        interface_review: InterfacePresentationReview,
        *,
        formal_solve_source: FormalSolveRecordSource | None = None,
        team_task_source: TeamTaskReviewSource | None = None,
    ) -> None:
        self._policy = policy
        self._catalog = catalog
        self._skill_tools = skill_tools
        self._journal = journal
        self._interface_review = interface_review
        self._formal_solve_source = formal_solve_source
        self._team_task_source = team_task_source

    def _review_context(self, state: dict[str, Any], now: datetime) -> ReviewContext:
        recent = tuple(datetime.fromisoformat(stamp) for stamp in state.get("tool_call_times", []))
        return ReviewContext(
            tenant_id=str(state.get("tenant_id", "")),
            user_id=str(state.get("user_id", "")),
            session_id=str(state.get("session_id", "")),
            active_skills=tuple(state.get("active_skills", [])),
            allowed_tools=(
                tuple(state["allowed_tools"]) if state.get("allowed_tools") is not None else None
            ),
            actor_kind=str(state.get("actor_kind", "main_assistant")),
            review_mode=state.get("review_mode", ReviewMode.AUTO.value),
            recent_call_times=recent,
            now=now,
            max_calls_per_window=self._policy.max_calls_per_window,
            window_seconds=self._policy.window_seconds,
            max_tool_calls=(
                state.get("max_tool_calls")
                if ActorKind.is_teammate(state.get("actor_kind"))
                else None
            ),
        )

    async def _build_review_context(
        self,
        state: dict[str, Any],
        now: datetime,
        batch_calls: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> ReviewContext:
        base = self._review_context(state, now)
        batch_entries = tuple(
            {
                "tool_call_id": str(call.get("id") or call.get("tool_call_id") or ""),
                "tool_name": str(call.get("name") or call.get("tool_name") or ""),
                "args": dict(call.get("args") or {}),
            }
            for call in batch_calls
        )
        context = replace(base, batch_tool_calls=batch_entries)
        complete_team_tasks = any(
            entry["tool_name"] == "update_team_task"
            and entry["args"].get("status") == "completed"
            for entry in batch_entries
        )
        needs_solve = complete_team_tasks or any(
            entry["tool_name"] == "submit_experiment_planning_report"
            for entry in batch_entries
        )
        if needs_solve:
            context = await self._with_solve_records(context, state)
        if complete_team_tasks:
            context = await self._with_team_task_records(context)
        return context

    async def _with_solve_records(
        self, context: ReviewContext, state: dict[str, Any]
    ) -> ReviewContext:
        if self._formal_solve_source is None:
            return context
        try:
            evidence = await self._formal_solve_source.fetch_solve_records(
                context.tenant_id, context.session_id
            )
        except Exception:
            return replace(
                context,
                confirmed_solve_runs=(),
                in_flight_solve_tool_call_ids=frozenset(),
                solve_records_loaded=False,
            )
        in_flight = {str(item) for item in evidence.in_flight_tool_call_ids}
        for wait in state.get("pending_waits") or []:
            if (
                isinstance(wait, Mapping)
                and wait.get("tool_name") == "solve_model"
                and wait.get("tool_call_id")
            ):
                in_flight.add(str(wait["tool_call_id"]))
        return replace(
            context,
            confirmed_solve_runs=tuple(evidence.confirmed_runs),
            in_flight_solve_tool_call_ids=frozenset(in_flight),
            solve_records_loaded=True,
        )

    async def _with_team_task_records(self, context: ReviewContext) -> ReviewContext:
        if self._team_task_source is None:
            return context
        try:
            evidence = await self._team_task_source.fetch_team_task_evidence(
                context.tenant_id, context.session_id
            )
        except Exception:
            return replace(
                context,
                team_tasks=(),
                verified_planning_report_ids=frozenset(),
                team_tasks_loaded=False,
            )
        return replace(
            context,
            team_tasks=tuple(evidence.team_tasks),
            verified_planning_report_ids=frozenset(evidence.verified_report_ids),
            team_tasks_loaded=True,
        )

    def _presentation_context(
        self, state: dict[str, Any], context: ReviewContext
    ) -> PresentationContext:
        base = PresentationContext(
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=context.session_id,
            actor_kind=context.actor_kind,
            actor_id=str(state.get("actor_id", "main")),
        )
        return PresentationTranscriptBuilder(self._catalog).enrich(base, state.get("messages", ()))

    async def auto_review(self, state: dict[str, Any]) -> dict[str, Any]:
        last = state["messages"][-1]
        calls = getattr(last, "tool_calls", None) or []
        now = datetime.now(UTC)
        context = await self._build_review_context(state, now, calls)
        decisions: list[dict[str, Any]] = []
        reviewed_calls = 0
        denials = PresentationDenialCounter.from_messages(state.get("messages", ()))
        presentation_aborted = False
        for call in calls:
            request = ReviewRequest(
                tool_call_id=str(call.get("id") or ""),
                tool_name=call["name"],
                args=dict(call.get("args") or {}),
            )
            if self._skill_tools.handles(request.tool_name):
                decisions.append(
                    {
                        "tool_call_id": request.tool_call_id,
                        "tool_name": request.tool_name,
                        "mcp_server": "runtime",
                        "args": request.args,
                        "review_result": ReviewDecision.ALLOW.value,
                        "decision": ReviewDecision.ALLOW.value,
                        "reason": "内置能力切换工具",
                        "rule": "builtin_tool",
                        "code": None,
                        "review_mode": context.review_mode,
                    }
                )
                continue
            reviewed_calls += 1
            mcp_server = self._catalog.mcp_server_for(request.tool_name)
            presentation: dict[str, Any] | None = None
            if self._interface_review.applies_to(request.tool_name):
                presentation_outcome = (
                    self._interface_review.retry_limit_outcome(request.args)
                    if denials.interrupted
                    else await self._interface_review.decide(
                        request, self._presentation_context(state, context)
                    )
                )
                denials.record(presentation_outcome.denied)
                presentation_aborted = presentation_aborted or denials.interrupted
                presentation = presentation_outcome.as_dict()
                if presentation_outcome.denied:
                    decisions.append(
                        {
                            "tool_call_id": request.tool_call_id,
                            "tool_name": request.tool_name,
                            "mcp_server": mcp_server,
                            "args": request.args,
                            "review_result": ReviewDecision.DENY.value,
                            "decision": ReviewDecision.DENY.value,
                            "reason": presentation_outcome.reason,
                            "rule": presentation_outcome.rule,
                            "code": presentation_outcome.code,
                            "review_mode": context.review_mode,
                            "presentation": presentation,
                            "presentation_retryable": not denials.interrupted,
                        }
                    )
                    await self._journal.record_decision(
                        state,
                        ReviewDecisionData(
                            tenant_id=str(state.get("tenant_id", "")),
                            tool_call_id=request.tool_call_id,
                            tool_name=request.tool_name,
                            mcp_server=mcp_server,
                            input=request.args,
                            decision=ReviewDecision.DENY,
                            reason=presentation_outcome.reason,
                            rule=presentation_outcome.rule,
                            review_mode=ReviewMode(context.review_mode),
                        ),
                        code=presentation_outcome.code,
                        presentation=presentation,
                    )
                    continue
            outcome = await self._policy.review(
                request,
                context,
                use_classifier=not self._interface_review.applies_to(request.tool_name),
            )
            decision_payload: dict[str, Any] = {
                "tool_call_id": request.tool_call_id,
                "tool_name": request.tool_name,
                "mcp_server": mcp_server,
                "args": request.args,
                "review_result": outcome.decision.value,
                "decision": outcome.decision.value,
                "reason": outcome.reason,
                "rule": outcome.rule,
                "code": outcome.code,
                "review_mode": context.review_mode,
            }
            if presentation is not None:
                decision_payload["presentation"] = presentation
            decisions.append(decision_payload)
            event = ReviewDecisionData(
                tenant_id=str(state.get("tenant_id", "")),
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                mcp_server=mcp_server,
                input=request.args,
                decision=outcome.decision,
                reason=outcome.reason,
                rule=outcome.rule,
                review_mode=ReviewMode(context.review_mode),
            )
            await self._journal.record_decision(
                state,
                event,
                code=outcome.code,
                presentation=presentation,
            )
        updates: dict[str, Any] = {
            "pending_review": {"decisions": decisions},
            "presentation_turn_aborted": presentation_aborted,
            "tool_call_times": [
                *state.get("tool_call_times", []),
                *[now.isoformat() for _ in range(reviewed_calls)],
            ],
        }
        escalated = [
            decision
            for decision in decisions
            if decision["decision"] == ReviewDecision.ESCALATE.value
        ]
        if escalated:
            gate = PendingGate.build(
                str(state.get("session_id", "")),
                [
                    GateReviewItem(
                        tool_call_id=decision["tool_call_id"],
                        tool_name=decision["tool_name"],
                        mcp_server=decision["mcp_server"],
                        args=decision["args"],
                        reason=decision["reason"],
                    )
                    for decision in escalated
                ],
                actor_kind=str(state.get("actor_kind", "main_assistant")),
                actor_id=str(state.get("actor_id", "main")),
                run_id=str(state.get("run_id", "")),
                user_id=str(state.get("user_id", "")),
                tenant_id=str(state.get("tenant_id", "")),
            )
            updates["pending_gate"] = gate.to_payload()
        else:
            updates["pending_gate"] = None
        return updates

    async def resolve_gate(self, state: dict[str, Any], response: Any) -> dict[str, Any]:
        gate = state["pending_gate"] or {}
        action = response.get("action") if isinstance(response, dict) else None
        args_override = response.get("args") if isinstance(response, dict) else None
        edits = response.get("edits") if isinstance(response, dict) else None
        context = self._review_context(state, datetime.now(UTC))
        pending = state.get("pending_review") or {}
        decisions = [dict(item) for item in pending.get("decisions", [])]
        for decision in decisions:
            if decision["decision"] != ReviewDecision.ESCALATE.value:
                continue
            await self._apply_gate_response(
                state, decision, action, args_override, edits or {}, context
            )
        resolved = [
            ReviewDecisionData(
                tenant_id=str(state.get("tenant_id", "")),
                tool_call_id=decision["tool_call_id"],
                tool_name=decision["tool_name"],
                mcp_server=decision["mcp_server"],
                input=decision["args"],
                decision=ReviewDecision(decision["decision"]),
                reason=decision["reason"],
                rule=decision["rule"],
                review_mode=ReviewMode(decision["review_mode"]),
            )
            for decision in decisions
            if decision["review_result"] == ReviewDecision.ESCALATE.value
        ]
        try:
            resolved_action = InterruptAction(action)
        except ValueError:
            resolved_action = InterruptAction.REJECT
        await self._journal.record_resolution(
            state, str(gate.get("interrupt_id", "")), resolved_action, resolved
        )
        return {"pending_review": {"decisions": decisions}, "pending_gate": None}

    async def _apply_gate_response(
        self,
        state: dict[str, Any],
        decision: dict[str, Any],
        action: str | None,
        args_override: dict[str, Any] | None,
        edits: dict[str, dict[str, Any]],
        context: ReviewContext,
    ) -> None:
        if action == InterruptAction.CONFIRM.value:
            decision["decision"] = ReviewDecision.ALLOW.value
            decision["reason"] = "用户已确认"
            decision["rule"] = "human_confirm"
            decision["code"] = None
            await self._interface_review.recheck_after_gate(
                decision, self._presentation_context(state, context), recheck_args=False
            )
            return
        if action == InterruptAction.REJECT.value:
            decision["decision"] = ReviewDecision.DENY.value
            decision["reason"] = "用户拒绝了该查询"
            decision["rule"] = "human_reject"
            decision["code"] = "USER_REJECTED"
            return
        if action == InterruptAction.EDIT.value:
            if edits:
                new_args = edits.get(decision["tool_call_id"])
                if new_args is None:
                    decision["decision"] = ReviewDecision.DENY.value
                    decision["reason"] = "批量编辑必须逐项指定全部待确认调用"
                    decision["rule"] = "human_edit"
                    decision["code"] = "EDIT_TARGET_REQUIRED"
                    return
            else:
                new_args = args_override
            new_args = new_args or decision["args"]
            decision["args"] = dict(new_args)
            edit_context = await self._build_review_context(
                state,
                datetime.now(UTC),
                [
                    {
                        "id": decision["tool_call_id"],
                        "name": decision["tool_name"],
                        "args": decision["args"],
                    }
                ],
            )
            evaluation = self._policy.evaluate_rules(
                ReviewRequest(
                    tool_call_id=decision["tool_call_id"],
                    tool_name=decision["tool_name"],
                    args=decision["args"],
                ),
                edit_context,
            )
            if not evaluation.allowed:
                primary = evaluation.primary
                assert primary is not None
                decision["decision"] = ReviewDecision.DENY.value
                decision["reason"] = primary.message
                decision["rule"] = primary.rule
                decision["code"] = primary.code
            else:
                decision["decision"] = ReviewDecision.ALLOW.value
                decision["reason"] = "用户已编辑参数并确认"
                decision["rule"] = "human_edit"
                decision["code"] = None
                await self._interface_review.recheck_after_gate(
                    decision,
                    self._presentation_context(state, edit_context),
                    recheck_args=True,
                )
            return
        decision["decision"] = ReviewDecision.DENY.value
        decision["reason"] = "无法识别的确认响应"
        decision["rule"] = "human_gate"
        decision["code"] = "INVALID_RESPONSE"

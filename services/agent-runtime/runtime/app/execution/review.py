from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sextans.contracts import (
    INTERFACE_TOOL_NAME,
    ActorKind,
    InterruptAction,
    InterruptResolvedData,
    ReviewDecision,
    ReviewDecisionData,
    ReviewMode,
    SSEEventType,
)

from runtime.app.execution.emitter import SessionEventEmitter
from runtime.app.execution.ports import TrajectoryRecorder
from runtime.app.gate.model import GateReviewItem, PendingGate
from runtime.app.presentation import PresentationContext, PresentationGate
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.policy import ReviewPolicy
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
        presentation: PresentationGate | None = None,
    ) -> None:
        self._policy = policy
        self._catalog = catalog
        self._skill_tools = skill_tools
        self._journal = journal
        self._presentation = presentation or PresentationGate.default()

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

    async def auto_review(self, state: dict[str, Any]) -> dict[str, Any]:
        last = state["messages"][-1]
        calls = getattr(last, "tool_calls", None) or []
        now = datetime.now(UTC)
        context = self._review_context(state, now)
        decisions: list[dict[str, Any]] = []
        reviewed_calls = 0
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
            presentation_audit: dict[str, Any] | None = None
            if request.tool_name == INTERFACE_TOOL_NAME:
                _descriptor, presentation_outcome = await self._presentation.review(
                    request.args,
                    PresentationContext(
                        tenant_id=context.tenant_id,
                        user_id=context.user_id,
                        session_id=context.session_id,
                        actor_kind=context.actor_kind,
                        actor_id=str(state.get("actor_id", "main")),
                    ),
                )
                presentation = presentation_outcome.as_dict()
                presentation_audit = presentation_outcome.audit_dict()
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
                            "presentation_audit": presentation_audit,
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
                        presentation=presentation_audit,
                    )
                    continue
            outcome = await self._policy.review(
                request,
                context,
                use_classifier=request.tool_name != INTERFACE_TOOL_NAME,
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
            if presentation_audit is not None:
                decision_payload["presentation_audit"] = presentation_audit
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
                presentation=presentation_audit,
            )
        updates: dict[str, Any] = {
            "pending_review": {"decisions": decisions},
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
            await self._apply_gate_response(decision, action, args_override, edits or {}, context)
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
            await self._apply_presentation_check(decision, context, recheck_args=False)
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
            evaluation = self._policy.evaluate_rules(
                ReviewRequest(
                    tool_call_id=decision["tool_call_id"],
                    tool_name=decision["tool_name"],
                    args=decision["args"],
                ),
                context,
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
                await self._apply_presentation_check(decision, context, recheck_args=True)
            return
        decision["decision"] = ReviewDecision.DENY.value
        decision["reason"] = "无法识别的确认响应"
        decision["rule"] = "human_gate"
        decision["code"] = "INVALID_RESPONSE"

    async def _apply_presentation_check(
        self, decision: dict[str, Any], context: ReviewContext, *, recheck_args: bool
    ) -> bool:
        """Re-runs deterministic presentation rules after a human gate confirms or edits."""
        if decision["tool_name"] != INTERFACE_TOOL_NAME:
            return True
        _descriptor, denial = await self._presentation.recheck(
            decision["args"],
            PresentationContext(
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                session_id=context.session_id,
                actor_kind=context.actor_kind,
            ),
        )
        if denial is not None:
            decision["decision"] = ReviewDecision.DENY.value
            decision["reason"] = denial.reason
            decision["rule"] = denial.rule
            decision["code"] = denial.code
            decision["presentation"] = denial.as_dict()
            decision["presentation_audit"] = denial.audit_dict()
            return False
        if recheck_args or decision.get("presentation") is None:
            allowed = self._presentation.deterministic_allow()
            decision["presentation"] = allowed.as_dict()
            decision["presentation_audit"] = allowed.audit_dict()
        return True

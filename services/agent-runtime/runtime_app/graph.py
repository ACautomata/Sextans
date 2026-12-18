from __future__ import annotations

import json
from collections.abc import Callable
from typing import Annotated, Any, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AnyMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    stage: str
    tenant_id: str
    user_id: str
    active_skills: list[str]
    pending_review: dict[str, Any] | None


ToolFn = Callable[[dict[str, Any]], Any]


class ReActGraph:
    """Generic ReAct graph: agent -> auto_review -> tools -> agent, or END.

    The three stages share this graph and differ only by configuration.
    """

    def __init__(
        self,
        llm: BaseChatModel,
        tools: dict[str, ToolFn] | None = None,
        checkpointer: Any = None,
    ) -> None:
        self._llm = llm
        self._registry: dict[str, ToolFn] = tools or {}
        self._checkpointer = checkpointer

    async def _agent_node(self, state: AgentState) -> dict[str, Any]:
        response = await self._llm.ainvoke(state["messages"])
        return {"messages": [response]}

    async def _auto_review_node(self, state: AgentState) -> dict[str, Any]:
        # Deterministic rule layer: allow every registered tool for now.
        last = state["messages"][-1]
        calls = getattr(last, "tool_calls", None) or []
        if all(call["name"] in self._registry for call in calls):
            return {"pending_review": {"decision": "allow"}}
        results: list[ToolMessage] = []
        for call in calls:
            if call["name"] not in self._registry:
                reason = {
                    "decision": "deny",
                    "reason": "tool not registered",
                    "tool": call["name"],
                }
            else:
                reason = {
                    "decision": "deny",
                    "reason": "batch denied by review",
                    "tool": call["name"],
                }
            results.append(
                ToolMessage(
                    content=json.dumps(reason, ensure_ascii=False),
                    tool_call_id=call["id"],
                    name=call["name"],
                )
            )
        return {"messages": results, "pending_review": None}

    async def _tools_node(self, state: AgentState) -> dict[str, Any]:
        last = state["messages"][-1]
        results: list[ToolMessage] = []
        for call in getattr(last, "tool_calls", None) or []:
            fn = self._registry.get(call["name"])
            if fn is None:
                payload: Any = {"error": "UNKNOWN_TOOL", "tool": call["name"]}
            else:
                payload = fn(call.get("args") or {})
            results.append(
                ToolMessage(
                    content=json.dumps(payload, ensure_ascii=False, default=str),
                    tool_call_id=call["id"],
                    name=call["name"],
                )
            )
        return {"messages": results}

    @staticmethod
    def _route_after_agent(state: AgentState) -> str:
        last = state["messages"][-1]
        return "auto_review" if getattr(last, "tool_calls", None) else END

    @staticmethod
    def _route_after_review(state: AgentState) -> str:
        review = state.get("pending_review") or {}
        return "tools" if review.get("decision") == "allow" else "agent"

    def compile(self):
        graph = StateGraph(AgentState)
        graph.add_node("agent", self._agent_node)
        graph.add_node("auto_review", self._auto_review_node)
        graph.add_node("tools", self._tools_node)
        graph.add_edge(START, "agent")
        graph.add_conditional_edges(
            "agent", self._route_after_agent, {"auto_review": "auto_review", END: END}
        )
        graph.add_conditional_edges(
            "auto_review", self._route_after_review, {"tools": "tools", "agent": "agent"}
        )
        graph.add_edge("tools", "agent")
        return graph.compile(checkpointer=self._checkpointer)

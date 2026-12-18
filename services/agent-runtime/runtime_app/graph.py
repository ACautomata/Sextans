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
    loop: str
    tenant_id: str
    user_id: str
    active_skills: list[str]
    pending_review: dict[str, Any] | None


ToolFn = Callable[[dict[str, Any]], Any]


def build_react_graph(
    llm: BaseChatModel,
    tools: dict[str, ToolFn] | None = None,
    checkpointer: Any = None,
):
    """Generic ReAct graph: agent -> auto_review -> tools -> agent, or END.

    The three stages share this graph and differ only by configuration.
    """
    registry: dict[str, ToolFn] = tools or {}

    async def agent_node(state: AgentState) -> dict[str, Any]:
        response = await llm.ainvoke(state["messages"])
        return {"messages": [response]}

    async def auto_review_node(state: AgentState) -> dict[str, Any]:
        # Deterministic rule layer: allow every registered tool for now.
        last = state["messages"][-1]
        calls = getattr(last, "tool_calls", None) or []
        for call in calls:
            if call["name"] not in registry:
                return {"pending_review": {"decision": "deny", "tool": call["name"]}}
        return {"pending_review": {"decision": "allow"}}

    async def tools_node(state: AgentState) -> dict[str, Any]:
        last = state["messages"][-1]
        results: list[ToolMessage] = []
        for call in getattr(last, "tool_calls", None) or []:
            fn = registry.get(call["name"])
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

    def route_after_agent(state: AgentState) -> str:
        last = state["messages"][-1]
        return "auto_review" if getattr(last, "tool_calls", None) else END

    def route_after_review(state: AgentState) -> str:
        review = state.get("pending_review") or {}
        return "tools" if review.get("decision") == "allow" else "agent"

    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_node("auto_review", auto_review_node)
    graph.add_node("tools", tools_node)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges(
        "agent", route_after_agent, {"auto_review": "auto_review", END: END}
    )
    graph.add_conditional_edges(
        "auto_review", route_after_review, {"tools": "tools", "agent": "agent"}
    )
    graph.add_edge("tools", "agent")
    return graph.compile(checkpointer=checkpointer)

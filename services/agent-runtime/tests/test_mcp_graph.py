from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from runtime_app.graph import ReActGraph
from runtime_app.llm import ScriptedChatModel
from runtime_app.runner import RunOrchestrator
from runtime_app.tools import ToolContext
from sextans_contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class InvokingToolModel(ScriptedChatModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        if any(m.type == "tool" for m in messages):
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content="已整理候选化合物"))]
            )
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "search_compounds",
                                "args": {"query": "碳酸乙烯酯", "top_k": 3},
                                "id": "call-1",
                            }
                        ],
                    )
                )
            ]
        )

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        if any(m.type == "tool" for m in messages):
            yield ChatGenerationChunk(message=AIMessageChunk(content="已整理候选化合物"))
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": "search_compounds",
                        "args": '{"query": "碳酸乙烯酯", "top_k": 3}',
                        "id": "call-1",
                        "index": 0,
                        "type": "tool_call_chunk",
                    }
                ],
            )
        )


class RecordingInvoker:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.contexts: list[ToolContext] = []
        self.args: list[dict[str, Any]] = []

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        self.args.append(args)
        self.contexts.append(context)
        return self.payload


def make_request() -> RuntimeRunRequest:
    return RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        stage="molecule",
        message=RuntimeMessage(
            id=uuid4(), seq=1, content=[{"type": "text", "text": "找碳酸酯类添加剂"}]
        ),
        request_id="req-42",
        active_skills=["molecule_screening"],
    )


async def test_graph_invokes_mcp_tool_with_run_context_and_emits_events() -> None:
    payload = {
        "ok": True,
        "schema_version": "1",
        "query": "碳酸乙烯酯",
        "items": [{"compound_id": "c1", "name": "碳酸乙烯酯"}],
        "total": 1,
        "summary": "检索「碳酸乙烯酯」共命中 1 个化合物",
    }
    invoker = RecordingInvoker(payload)
    writer = FakeEventWriter()
    graph = ReActGraph(
        InvokingToolModel(delay_seconds=0),
        tools={"search_compounds": invoker},
        checkpointer=InMemorySaver(),
        events=writer,
    ).compile()
    request = make_request()

    await RunOrchestrator(graph, writer).run(request, "run-1")

    assert invoker.args == [{"query": "碳酸乙烯酯", "top_k": 3}]
    context = invoker.contexts[0]
    assert context.tenant_id == str(request.tenant_id)
    assert context.user_id == str(request.user_id)
    assert context.session_id == str(request.session_id)
    assert context.request_id == "req-42"
    assert context.tool_call_id == "call-1"

    started = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_STARTED)
    assert started[2]["tenant_id"] == str(request.tenant_id)
    assert started[2]["tool_name"] == "search_compounds"
    assert started[2]["input"] == {"query": "碳酸乙烯酯", "top_k": 3}

    completed = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED)
    assert completed[2]["tenant_id"] == str(request.tenant_id)
    assert completed[2]["status"] == "success"
    assert completed[2]["output"] == payload
    assert completed[2]["duration_ms"] >= 0

    snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
    messages = snapshot.values["messages"]
    assert [m.type for m in messages] == ["human", "ai", "tool", "ai"]
    assert json.loads(messages[2].content) == payload
    assert messages[-1].content == "已整理候选化合物"


async def test_tool_failure_returns_contract_error_to_llm_without_aborting_run() -> None:
    error_payload = {
        "ok": False,
        "error": {
            "code": "INVALID_INPUT",
            "message": "查询参数不符合要求",
            "retryable": False,
            "details": {},
        },
    }
    invoker = RecordingInvoker(error_payload)
    writer = FakeEventWriter()
    graph = ReActGraph(
        InvokingToolModel(delay_seconds=0),
        tools={"search_compounds": invoker},
        checkpointer=InMemorySaver(),
        events=writer,
    ).compile()
    request = make_request()

    await RunOrchestrator(graph, writer).run(request, "run-2")

    completed = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED)
    assert completed[2]["status"] == "error"
    assert completed[2]["error"]["code"] == "INVALID_INPUT"
    assert writer.events[-1][1] == SSEEventType.RUN_COMPLETED
    snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
    tool_message = snapshot.values["messages"][2]
    assert json.loads(tool_message.content) == error_payload

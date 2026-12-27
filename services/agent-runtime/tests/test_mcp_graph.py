from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from runtime.app.tools import ToolContext
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class InvokingToolModel(BaseChatModel):
    delay_seconds: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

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

    async def _astream(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs):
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










@dataclass
class FakeStructuredResult:
    structured_content: dict[str, Any]
    is_error: bool = False
    content: list[Any] = field(default_factory=list)


class DelayedMcpClient:
    """Stands in for fastmcp.Client with a configurable response delay."""

    def __init__(self, delay: float, result: FakeStructuredResult) -> None:
        self._delay = delay
        self._result = result

    async def __aenter__(self) -> DelayedMcpClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def call_tool_mcp(self, name: str, arguments: dict[str, Any]) -> FakeStructuredResult:
        await asyncio.sleep(self._delay)
        return self._result


class DelayedMcpFactory:
    def __init__(self, delay: float, result: FakeStructuredResult) -> None:
        self._delay = delay
        self._result = result

    def __call__(self, server: McpServerConfig, token: str) -> DelayedMcpClient:
        return DelayedMcpClient(self._delay, self._result)


class McpToolFixture:
    """Builds a timed McpTool wired to a delayed fake MCP transport."""

    def __init__(
        self,
        factory: DelayedMcpFactory,
        timeout_seconds: float,
        max_retries: int = 0,
    ) -> None:
        client = McpToolClient(
            McpServerConfig(
                name="compound",
                url="http://compound.local/mcp",
                scope="mcp:compound",
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                retry_backoff_seconds=0.0,
            ),
            "test-internal-jwt-secret-for-runtime-mcp",
            client_factory=factory,
        )
        self.tool = McpTool(client, "search_compounds")


class TestMcpGraph:
    def make_request(self) -> RuntimeRunRequest:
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

    async def test_graph_invokes_mcp_tool_with_run_context_and_emits_events(self) -> None:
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
        request = self.make_request()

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

    async def test_tool_failure_returns_contract_error_to_llm_without_aborting_run(self) -> None:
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
        request = self.make_request()

        await RunOrchestrator(graph, writer).run(request, "run-2")

        completed = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED)
        assert completed[2]["status"] == "error"
        assert completed[2]["error"]["code"] == "INVALID_INPUT"
        assert writer.events[-1][1] == SSEEventType.RUN_COMPLETED
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = snapshot.values["messages"][2]
        assert json.loads(tool_message.content) == error_payload

    async def test_tools_node_executes_parallel_tool_calls_concurrently(self) -> None:
        active = 0
        max_active = 0
        both_entered = asyncio.Event()

        async def slow_tool(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            if active == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2)
            active -= 1
            return {"ok": True, "tool": args["query"]}

        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "a"}, "id": "call-a"},
                        {"name": "search_knowledge", "args": {"query": "b"}, "id": "call-b"},
                    ],
                ),
                AIMessage(content="已完成"),
            ]
        )
        writer = FakeEventWriter()
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        graph = ReActGraph(
            model,
            tools={"search_compounds": slow_tool, "search_knowledge": slow_tool},
            checkpointer=InMemorySaver(),
            skills=skills,
            catalog=catalog,
            events=writer,
        ).compile()
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "并行调用"}]
            ),
            request_id="req-parallel",
            active_skills=["molecule_screening", "literature_search"],
        )
        await RunOrchestrator(graph, writer).run(request, "run-parallel")

        assert max_active == 2
        started = [
            e[2]["tool_call_id"]
            for e in writer.events
            if e[1] == SSEEventType.TOOL_CALL_STARTED
        ]
        completed = [
            e[2]["tool_call_id"]
            for e in writer.events
            if e[1] == SSEEventType.TOOL_CALL_COMPLETED
        ]
        assert started == ["call-a", "call-b"]
        assert completed == ["call-a", "call-b"]
        types = [e[1] for e in writer.events]
        assert types.index(SSEEventType.TOOL_CALL_STARTED) < types.index(
            SSEEventType.TOOL_CALL_COMPLETED
        )
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_messages = [m for m in snapshot.values["messages"] if m.type == "tool"]
        assert [m.tool_call_id for m in tool_messages] == ["call-a", "call-b"]
        assert [json.loads(m.content)["tool"] for m in tool_messages] == ["a", "b"]

    async def test_mcp_tool_budget_overrides_generic_graph_tool_timeout(self) -> None:
        payload = {"ok": True, "items": [{"compound_id": "c1"}], "total": 1}
        factory = DelayedMcpFactory(0.08, FakeStructuredResult(structured_content=payload))
        tool = McpToolFixture(factory, timeout_seconds=0.5).tool
        writer = FakeEventWriter()
        graph = ReActGraph(
            InvokingToolModel(delay_seconds=0),
            tools={"search_compounds": tool},
            checkpointer=InMemorySaver(),
            events=writer,
            tool_timeout_seconds=0.02,
        ).compile()

        await RunOrchestrator(graph, writer).run(self.make_request(), "run-budget")

        completed = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED)[2]
        assert completed["status"] == "success"
        assert completed["output"] == payload

    async def test_mcp_client_timeout_is_reported_as_tool_timeout_status(self) -> None:
        factory = DelayedMcpFactory(1.0, FakeStructuredResult(structured_content={"ok": True}))
        tool = McpToolFixture(factory, timeout_seconds=0.03).tool
        writer = FakeEventWriter()
        graph = ReActGraph(
            InvokingToolModel(delay_seconds=0),
            tools={"search_compounds": tool},
            checkpointer=InMemorySaver(),
            events=writer,
        ).compile()

        started = time.monotonic()
        await RunOrchestrator(graph, writer).run(self.make_request(), "run-timeout")
        elapsed = time.monotonic() - started

        completed = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED)[2]
        assert completed["status"] == "timeout"
        assert completed["error"]["code"] == "TIMEOUT"
        assert completed["error"]["retryable"] is True
        assert elapsed < 0.5

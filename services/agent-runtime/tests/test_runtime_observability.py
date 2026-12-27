from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.llm import LangChainChatModel, ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.metrics import RuntimeMetrics
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.common import InternalToken, LogContext
from sextans.contracts import (
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
)
from sextans.llm.provider import (
    ChatChunk,
    ChatMessage,
    ChatModel,
    ChatResponse,
    ModelEndpoint,
    ModelPurpose,
    TokenUsage,
)
from starlette.requests import Request
from starlette.responses import Response


class FakeEventWriter:
    def __init__(self, stream_length: int = 0) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []
        self._stream_length = stream_length

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    async def stream_length(self, key: str) -> int:
        return self._stream_length


class CapturingOrchestrator:
    def __init__(self, captured: dict[str, str | None]) -> None:
        self._captured = captured

    async def run(self, payload, run_id):
        self._captured.update(LogContext.snapshot())
        await asyncio.sleep(0)


class FakeChatProvider:
    def __init__(self) -> None:
        self.usage = TokenUsage(prompt_tokens=11, completion_tokens=7)

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools=(),
        tool_choice=None,
    ) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(delta="hi", finish_reason="stop", usage=self.usage)

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools=(),
        tool_choice=None,
    ) -> ChatResponse:
        return ChatResponse(content="hi", model=endpoint.model, usage=self.usage)

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None


class TestRuntimeObservability:
    @pytest.fixture(autouse=True)
    def reset_runtime_metrics(self):
        RuntimeMetrics.reset()
        yield
        RuntimeMetrics.reset()

    def build_chat_model(self) -> LangChainChatModel:
        endpoint = ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url="http://localhost:8000/v1",
            model="main-model",
        )
        return LangChainChatModel(ChatModel(FakeChatProvider(), endpoint))

    def make_run_request(self) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "找成膜添加剂"}]
            ),
            request_id="req-1",
            active_skills=["molecule_screening"],
        )

    async def test_metrics_endpoint_returns_prometheus_text_and_records_requests(self) -> None:
        runtime = RuntimeApplication()
        transport = httpx.ASGITransport(app=runtime.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/healthz")
            assert health.status_code == 200
            response = await client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        body = response.text
        assert 'sextans_build_info{service="agent-runtime"' in body
        assert (
            'sextans_http_requests_total{method="GET",route="/healthz",'
            'service="agent-runtime",status="200"} 1.0'
        ) in body
        assert "sextans_http_request_duration_seconds_count" in body

    async def test_metrics_endpoint_reports_handoff_queue_depth(self) -> None:
        runtime = RuntimeApplication()
        runtime._events = FakeEventWriter(stream_length=5)
        transport = httpx.ASGITransport(app=runtime.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/metrics")
        assert (
            'sextans_queue_depth{queue="handoff_events",service="agent-runtime"} 5.0'
            in response.text
        )

    async def test_tool_call_duration_is_recorded(self) -> None:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        events = FakeEventWriter()
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "成膜添加剂"},
                            "id": "call-1",
                        }
                    ],
                ),
                AIMessage(content="已完成"),
            ]
        )
        graph = ReActGraph(
            model,
            tools={"search_compounds": lambda args: {"ok": True}},
            checkpointer=InMemorySaver(),
            policy=None,
            skills=skills,
            catalog=catalog,
            events=events,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills
        )
        await orchestrator.run(self.make_run_request(), "run-1")
        body = RuntimeMetrics.service().render()
        assert (
            'sextans_tool_call_duration_seconds_count{service="agent-runtime",'
            'status="success",tool="search_compounds"} 1'
        ) in body

    async def test_llm_token_usage_is_recorded_for_stream_and_complete(self) -> None:
        model = self.build_chat_model()
        chunks = [chunk async for chunk in model._astream([HumanMessage(content="hi")])]
        assert chunks
        await model._agenerate([HumanMessage(content="hi")])
        body = RuntimeMetrics.service().render()
        assert (
            'sextans_llm_tokens_total{kind="prompt",model="main-model",'
            'purpose="agent_main",service="agent-runtime"} 22.0'
        ) in body
        assert (
            'sextans_llm_tokens_total{kind="completion",model="main-model",'
            'purpose="agent_main",service="agent-runtime"} 14.0'
        ) in body

    async def test_request_id_middleware_binds_log_context_and_records_metrics(self) -> None:
        runtime = RuntimeApplication()
        captured: dict[str, str | None] = {}

        async def call_next(request: Request) -> Response:
            captured.update(LogContext.snapshot())
            return Response("ok")

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/healthz",
            "headers": [(b"x-request-id", b"req-7")],
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("test", 1),
            "root_path": "",
        }
        response = await runtime.request_id_middleware(Request(scope), call_next)
        assert response.headers["X-Request-ID"] == "req-7"
        assert captured["request_id"] == "req-7"
        assert LogContext.snapshot()["request_id"] is None
        assert (
            'sextans_http_requests_total{method="GET",route="/healthz",'
            'service="agent-runtime",status="200"} 1.0'
        ) in RuntimeMetrics.service().render()

    async def test_start_run_binds_tenant_and_session_log_context(self, monkeypatch) -> None:
        runtime = RuntimeApplication()
        captured: dict[str, str | None] = {}
        run_request = self.make_run_request()

        runtime._orchestrator = CapturingOrchestrator(captured)
        token = InternalToken.issue(
            secret=os.environ["INTERNAL_JWT_SECRET"],
            tenant_id=str(run_request.tenant_id),
            user_id=str(run_request.user_id),
            request_id=run_request.request_id,
            scope="runtime:run",
        )
        await runtime.start_run(str(run_request.session_id), run_request, f"Bearer {token}")
        await asyncio.gather(*list(runtime._runs.tasks))
        assert captured["tenant_id"] == str(run_request.tenant_id)
        assert captured["session_id"] == str(run_request.session_id)

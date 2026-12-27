from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from runtime.app.review.model import REVIEW_CLASSIFIER_MARKER
from runtime.app.skills.catalog import ToolCatalog
from sextans.evals.adapter.chat_model import EvalChatModel
from sextans.evals.adapter.replay_tools import ReplayToolSet
from sextans.evals.application.dataset.model import EvalCase, ExpectedToolCall
from sextans.evals.application.protocol import ToolProtocol
from sextans.evals.application.runner.runner import EvalRunner
from sextans.llm.provider import (
    ChatChunk,
    ChatMessage,
    ChatModel,
    ChatResponse,
    ModelEndpoint,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    ToolCall,
    ToolChoice,
    ToolSpec,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REPLAY = REPO_ROOT / "evals" / "replay"


@dataclass(frozen=True)
class CapturedProviderRequest:
    """One provider request captured by the offline fake during a native eval run."""

    messages: tuple[ChatMessage, ...]
    tools: tuple[ToolSpec, ...]
    streamed: bool


class NativeToolFakeProvider:
    """Offline fake ChatProvider that streams native tool calls then a final answer.

    Tool calls are scripted in order; once the scripted calls are consumed the provider
    answers the review classifier, or returns the final text for the agent turn.
    """

    def __init__(
        self,
        tool_calls: Sequence[tuple[str, dict[str, Any]]] | None = None,
        final_content: str = "已完成任务。",
    ) -> None:
        self._tool_calls = (
            list(tool_calls)
            if tool_calls is not None
            else [("search_compounds", {"query": "成膜添加剂", "top_k": 3})]
        )
        self._final_content = final_content
        self.requests: list[CapturedProviderRequest] = []

    def agent_requests(self) -> list[CapturedProviderRequest]:
        return [request for request in self.requests if not self._is_review(request)]

    def _is_review(self, request: CapturedProviderRequest) -> bool:
        return any(
            item.role == "system" and REVIEW_CLASSIFIER_MARKER in item.content
            for item in request.messages
        )

    def _reply(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec],
        *,
        streamed: bool,
    ) -> ChatResponse:
        captured = CapturedProviderRequest(tuple(messages), tuple(tools), streamed)
        self.requests.append(captured)
        if self._is_review(captured):
            return ChatResponse(
                content='{"decision": "allow", "reason": "常规查询，符合当前任务范围"}',
                model=endpoint.model,
            )
        produced = sum(
            1 for item in messages if item.role == "assistant" and item.tool_calls
        )
        if produced < len(self._tool_calls):
            name, arguments = self._tool_calls[produced]
            call = ToolCall(
                id=f"call-{produced + 1}",
                name=name,
                arguments=json.dumps(arguments, ensure_ascii=False),
            )
            return ChatResponse(content="", model=endpoint.model, tool_calls=(call,))
        return ChatResponse(content=self._final_content, model=endpoint.model)

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk]:
        response = self._reply(messages, endpoint, tools, streamed=True)
        if response.tool_calls:
            yield ChatChunk(delta="", finish_reason="tool_calls", tool_calls=response.tool_calls)
            return
        yield ChatChunk(delta=response.content, finish_reason="stop")

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ChatResponse:
        return self._reply(messages, endpoint, tools, streamed=False)

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None


class LegacyJsonFakeProvider:
    """Offline fake ChatProvider that answers with the legacy JSON tool-calling protocol."""

    def __init__(self, reply: str) -> None:
        self._reply = reply
        self.requests: list[CapturedProviderRequest] = []

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk]:
        response = await self.complete(
            messages, endpoint, tools=tools, tool_choice=tool_choice
        )
        yield ChatChunk(delta=response.content, finish_reason="stop")

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ChatResponse:
        self.requests.append(
            CapturedProviderRequest(tuple(messages), tuple(tools), streamed=False)
        )
        return ChatResponse(content=self._reply, model=endpoint.model)

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None


class StreamingToolCallHttpProvider:
    """Offline fake OpenAI-compatible SSE endpoint for streaming native tool calls."""

    def __init__(
        self,
        tool_name: str = "list_templates",
        arguments: str = "{}",
        final_content: str = "已完成任务。",
    ) -> None:
        self._tool_name = tool_name
        self._arguments = arguments
        self._final_content = final_content
        self.payloads: list[dict[str, Any]] = []

    def agent_payloads(self) -> list[dict[str, Any]]:
        return [payload for payload in self.payloads if not self._is_review(payload)]

    def _is_review(self, payload: dict[str, Any]) -> bool:
        return any(
            message.get("role") == "system"
            and REVIEW_CLASSIFIER_MARKER in str(message.get("content"))
            for message in payload.get("messages", [])
        )

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        payload = json.loads(request.content)
        self.payloads.append(payload)
        if self._is_review(payload):
            return self._sse(
                [
                    self._chunk(
                        {"content": '{"decision": "allow", "reason": "常规查询，符合当前任务范围"}'}
                    ),
                    self._chunk({}, finish_reason="stop"),
                ]
            )
        has_tool_result = any(
            message.get("role") == "tool" for message in payload.get("messages", [])
        )
        if has_tool_result:
            return self._sse(
                [
                    self._chunk({"content": self._final_content}),
                    self._chunk({}, finish_reason="stop"),
                ]
            )
        midpoint = max(1, len(self._arguments) // 2)
        lines = [
            *self._tool_call_chunk(
                0,
                call_id="call-1",
                name=self._tool_name,
                arguments=self._arguments[:midpoint],
            ),
            *self._tool_call_chunk(0, arguments=self._arguments[midpoint:]),
            self._chunk({}, finish_reason="tool_calls"),
        ]
        return self._sse(lines)

    def _chunk(self, delta: dict[str, Any], finish_reason: str | None = None) -> str:
        payload = {
            "id": "chatcmpl-eval",
            "object": "chat.completion.chunk",
            "model": "fake-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _tool_call_chunk(
        self,
        index: int,
        *,
        call_id: str | None = None,
        name: str | None = None,
        arguments: str = "",
    ) -> list[str]:
        function: dict[str, Any] = {"arguments": arguments}
        if name is not None:
            function["name"] = name
        call: dict[str, Any] = {"index": index, "type": "function", "function": function}
        if call_id is not None:
            call["id"] = call_id
        return [self._chunk({"tool_calls": [call]})]

    def _sse(self, lines: Sequence[str]) -> httpx.Response:
        body = "".join(lines) + "data: [DONE]\n\n"
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=body.encode("utf-8"),
        )


class TestNativeToolProtocol:
    def endpoint(self) -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url="http://fake.local/v1",
            model="fake-model",
        )

    async def test_native_bind_tools_sends_schema_and_parses_tool_calls(self) -> None:
        provider = NativeToolFakeProvider()
        model = EvalChatModel(
            ChatModel(provider, self.endpoint()),
            ToolCatalog.default(),
            protocol=ToolProtocol.NATIVE,
        )
        bound = model.bind_tools(ToolCatalog.default().tool_schemas())

        response = await bound.ainvoke(
            [SystemMessage(content="你是助手"), HumanMessage(content="找成膜添加剂")]
        )

        assert isinstance(response, AIMessage)
        assert response.tool_calls[0]["name"] == "search_compounds"
        assert response.tool_calls[0]["args"] == {"query": "成膜添加剂", "top_k": 3}
        assert response.tool_calls[0]["id"] == "call-1"
        assert len(provider.requests) == 1
        sent_tools = provider.requests[0].tools
        assert {spec.name for spec in sent_tools} >= {
            "search_compounds",
            "compute_properties",
            "list_templates",
        }
        search = next(spec for spec in sent_tools if spec.name == "search_compounds")
        assert search.description
        assert search.parameters["properties"]["query"]["type"] == "string"
        assert search.parameters["required"] == ["query"]
        assert "工具调用协议" not in provider.requests[0].messages[0].content

    async def test_native_streaming_tool_call_executes_tool_and_sends_result_back(self) -> None:
        provider = NativeToolFakeProvider(
            tool_calls=[("list_templates", {})], final_content="已完成任务。"
        )
        model = EvalChatModel(
            ChatModel(provider, self.endpoint()),
            ToolCatalog.default(),
            protocol=ToolProtocol.NATIVE,
        )
        runner = EvalRunner(model, model, ReplayToolSet(REPLAY))
        case = EvalCase(
            case_id="material-001",
            stage="material",
            task="为高镍三元电解液候选配方生成电解液配制实验方案",
            active_skills=["material_writing"],
            expected_tool_calls=[ExpectedToolCall(tool="list_templates")],
        )

        trace = await runner.run_case(case)

        assert trace.run_error is None
        assert [call.tool_name for call in trace.tool_calls] == ["list_templates"]
        assert trace.tool_calls[0].status == "success"
        assert trace.final_answer == "已完成任务。"
        agent_requests = provider.agent_requests()
        assert len(agent_requests) == 2
        first, second = agent_requests
        assert first.streamed is True
        assert {spec.name for spec in first.tools} >= {
            "list_templates",
            "render_experiment_plan",
            "activate_skill",
            "deactivate_skill",
        }
        assert "expression" not in json.dumps([spec.parameters for spec in first.tools])
        assert all(
            "工具调用协议（离线评测适配器）" not in item.content
            for item in first.messages
            if item.role == "system"
        )
        assistant_turn = next(
            item for item in second.messages if item.role == "assistant" and item.tool_calls
        )
        assert assistant_turn.tool_calls[0].id == "call-1"
        assert assistant_turn.tool_calls[0].name == "list_templates"
        tool_result = next(item for item in second.messages if item.role == "tool")
        assert tool_result.tool_call_id == "call-1"
        assert tool_result.name == "list_templates"
        assert json.loads(tool_result.content)["ok"] is True
        assert second.streamed is True

    async def test_legacy_json_protocol_remains_default_and_does_not_send_native_tools(
        self,
    ) -> None:
        reply = json.dumps(
            {
                "tool_calls": [{"name": "search_compounds", "args": {"query": "成膜添加剂"}}],
                "content": "",
            },
            ensure_ascii=False,
        )
        provider = LegacyJsonFakeProvider(reply)
        model = EvalChatModel(ChatModel(provider, self.endpoint()), ToolCatalog.default())

        bound = model.bind_tools(ToolCatalog.default().tool_schemas())
        response = await bound.ainvoke(
            [SystemMessage(content="你是助手"), HumanMessage(content="找成膜添加剂")]
        )

        assert isinstance(response, AIMessage)
        assert response.tool_calls[0]["name"] == "search_compounds"
        assert response.tool_calls[0]["args"] == {"query": "成膜添加剂"}
        assert provider.requests[0].tools == ()
        protocol_prompt = provider.requests[0].messages[0].content
        assert "工具调用协议（离线评测适配器）" in protocol_prompt
        assert "search_compounds" in protocol_prompt

    async def test_native_streaming_openai_provider_merges_fragments_and_sends_tool_result(
        self,
    ) -> None:
        transport = StreamingToolCallHttpProvider(
            tool_name="list_templates", arguments="{}", final_content="已完成任务。"
        )
        provider = OpenAICompatibleChatProvider(transport=httpx.MockTransport(transport))
        model = EvalChatModel(
            ChatModel(provider, self.endpoint()),
            ToolCatalog.default(),
            protocol=ToolProtocol.NATIVE,
        )
        runner = EvalRunner(model, model, ReplayToolSet(REPLAY))
        case = EvalCase(
            case_id="material-001",
            stage="material",
            task="为高镍三元电解液候选配方生成电解液配制实验方案",
            active_skills=["material_writing"],
            expected_tool_calls=[ExpectedToolCall(tool="list_templates")],
        )

        trace = await runner.run_case(case)

        assert trace.run_error is None
        assert [call.tool_name for call in trace.tool_calls] == ["list_templates"]
        assert trace.tool_calls[0].status == "success"
        assert trace.final_answer == "已完成任务。"
        agent_payloads = transport.agent_payloads()
        assert len(agent_payloads) == 2
        first, second = agent_payloads
        assert first["stream"] is True
        sent_tools = {item["function"]["name"]: item["function"] for item in first["tools"]}
        assert sent_tools["list_templates"]["description"]
        assert sent_tools["list_templates"]["parameters"]["type"] == "object"
        assert sent_tools["render_experiment_plan"]["parameters"]["required"] == [
            "template_id",
            "params",
        ]
        assistant_turn = next(
            message
            for message in second["messages"]
            if message["role"] == "assistant" and message.get("tool_calls")
        )
        assert assistant_turn["tool_calls"][0]["id"] == "call-1"
        assert assistant_turn["tool_calls"][0]["function"] == {
            "name": "list_templates",
            "arguments": "{}",
        }
        tool_message = next(message for message in second["messages"] if message["role"] == "tool")
        assert tool_message["tool_call_id"] == "call-1"
        assert tool_message["name"] == "list_templates"
        assert json.loads(tool_message["content"])["ok"] is True

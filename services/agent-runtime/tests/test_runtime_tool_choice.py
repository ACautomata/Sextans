from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from langchain_core.messages import HumanMessage
from runtime.app.llm import LangChainChatModel
from sextans.llm.provider import (
    LLMProvider,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    ProviderSettings,
    ScriptedEmbeddingProvider,
)

TOOL_SCHEMAS = [
    {
        "name": "search_compounds",
        "description": "按关键词检索化合物库",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    }
]


class RecordingOpenAIHandler:
    """Mock OpenAI-compatible transport that records request bodies."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if body.get("stream"):
            return httpx.Response(
                200,
                text=self._stream_reply(),
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "model": "main-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "已收到"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    @staticmethod
    def _stream_reply() -> str:
        chunks = [
            {"choices": [{"index": 0, "delta": {"content": "已"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


class TestToolChoicePropagation:
    def provider(self, handler: RecordingOpenAIHandler) -> LLMProvider:
        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000",
                "MODEL_NAME": "main-model",
            }
        )
        return LLMProvider(
            settings,
            OpenAICompatibleChatProvider(transport=httpx.MockTransport(handler)),
            ScriptedEmbeddingProvider(),
        )

    @pytest.mark.parametrize(
        ("tool_choice", "expected"),
        [
            ("auto", "auto"),
            ("none", "none"),
            ("required", "required"),
            (
                "search_compounds",
                {"type": "function", "function": {"name": "search_compounds"}},
            ),
        ],
    )
    @pytest.mark.parametrize("stream", [False, True], ids=["complete", "stream"])
    async def test_bind_tools_forwards_tool_choice_to_provider_request(
        self, tool_choice: str, expected: Any, stream: bool
    ) -> None:
        handler = RecordingOpenAIHandler()
        provider = self.provider(handler)
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            bound = model.bind_tools(TOOL_SCHEMAS, tool_choice=tool_choice)
            if stream:
                chunks = [
                    chunk async for chunk in bound.astream([HumanMessage(content="找成膜添加剂")])
                ]
                assert chunks
            else:
                response = await bound.ainvoke([HumanMessage(content="找成膜添加剂")])
                assert response.content == "已收到"
        finally:
            await provider.aclose()

        assert len(handler.bodies) == 1
        body = handler.bodies[0]
        assert body["tool_choice"] == expected
        assert body["tools"] == [
            {
                "type": "function",
                "function": {
                    "name": "search_compounds",
                    "description": "按关键词检索化合物库",
                    "parameters": TOOL_SCHEMAS[0]["parameters"],
                },
            }
        ]

    async def test_bind_tools_omits_tool_choice_when_not_requested(self) -> None:
        handler = RecordingOpenAIHandler()
        provider = self.provider(handler)
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            bound = model.bind_tools(TOOL_SCHEMAS)
            await bound.ainvoke([HumanMessage(content="找成膜添加剂")])
        finally:
            await provider.aclose()

        assert "tool_choice" not in handler.bodies[0]

    @pytest.mark.parametrize(
        ("tool_choice", "tools"),
        [
            ("missing_tool", TOOL_SCHEMAS),
            ("", TOOL_SCHEMAS),
            (123, TOOL_SCHEMAS),
            ({"type": "function", "function": {"name": "search_compounds"}}, TOOL_SCHEMAS),
            ("auto", []),
            ("search_compounds", []),
        ],
    )
    async def test_bind_tools_rejects_illegal_tool_choice_without_request(
        self, tool_choice: Any, tools: list[dict[str, Any]]
    ) -> None:
        handler = RecordingOpenAIHandler()
        provider = self.provider(handler)
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            with pytest.raises(ValueError, match="tool_choice"):
                model.bind_tools(tools, tool_choice=tool_choice)
        finally:
            await provider.aclose()

        assert handler.bodies == []

    async def test_invoke_rejects_illegal_call_time_tool_choice_without_request(self) -> None:
        handler = RecordingOpenAIHandler()
        provider = self.provider(handler)
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            with pytest.raises(ValueError, match="missing_tool"):
                await model.ainvoke(
                    [HumanMessage(content="找成膜添加剂")],
                    tools=TOOL_SCHEMAS,
                    tool_choice="missing_tool",
                )
        finally:
            await provider.aclose()

        assert handler.bodies == []

    async def test_invoke_forwards_call_time_tool_choice(self) -> None:
        handler = RecordingOpenAIHandler()
        provider = self.provider(handler)
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            await model.ainvoke(
                [HumanMessage(content="找成膜添加剂")],
                tools=TOOL_SCHEMAS,
                tool_choice="required",
            )
        finally:
            await provider.aclose()

        assert handler.bodies[0]["tool_choice"] == "required"

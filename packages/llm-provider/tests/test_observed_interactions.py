from __future__ import annotations

import json
import os

import httpx
from sextans.llm.provider import (
    ChatMessage,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    ProviderSettings,
)


class TestObservedInteractions:
    async def test_provider_preserves_observed_wire_interactions_without_credentials(self) -> None:
        seen: list[httpx.Request] = []
        chunks = [
            {
                "id": "chatcmpl-observed",
                "model": "main-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "结论", "reasoning_content": "provider 显式推理"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
                "provider_extension": {"request_id": "provider-req-1"},
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            body = (
                "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

        os.environ["API_KEY"] = "secret-key-not-in-archive"
        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://provider:8000",
                "API_KEY": "secret-key-not-in-archive",
                "MODEL_NAME": "main-model",
            }
        )
        endpoint = settings.endpoint(ModelPurpose.AGENT_MAIN)
        provider = OpenAICompatibleChatProvider(transport=httpx.MockTransport(handler))
        observations = [
            item
            async for item in provider.observed_stream(
                [ChatMessage(role="user", content="查询")], endpoint
            )
            if hasattr(item, "phase")
        ]
        responses = [item.raw for item in observations if item.phase == "response"]
        assert responses == chunks
        assert "reasoning_content" in json.dumps(responses)

        assert seen[0].headers["Authorization"] == "Bearer secret-key-not-in-archive"
        request = next(item for item in observations if item.phase == "request")
        assert request.raw["messages"] == [{"role": "user", "content": "查询"}]
        assert "Authorization" not in json.dumps(request.raw)
        assert "secret-key-not-in-archive" not in json.dumps([item.raw for item in observations])

    async def test_observations_are_drained_per_model_turn_without_duplicates(self) -> None:
        chunks = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "结论", "reasoning_content": "显式推理"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1},
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            return httpx.Response(200, text=body + "data: [DONE]\n\n")

        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://provider:8000",
                "MODEL_NAME": "main-model",
            }
        )
        provider = OpenAICompatibleChatProvider(transport=httpx.MockTransport(handler))
        endpoint = settings.endpoint(ModelPurpose.AGENT_MAIN)
        first = [
            item
            async for item in provider.observed_stream(
                [ChatMessage(role="user", content="第一轮")], endpoint
            )
            if hasattr(item, "phase")
        ]
        second = [
            item
            async for item in provider.observed_stream(
                [ChatMessage(role="user", content="第二轮")], endpoint
            )
            if hasattr(item, "phase")
        ]

        assert [item.phase for item in first] == ["request", "response"]
        assert [item.phase for item in second] == ["request", "response"]
        assert second[0].raw["messages"] == [{"role": "user", "content": "第二轮"}]
        assert second[1].raw["usage"] == {"prompt_tokens": 4, "completion_tokens": 1}

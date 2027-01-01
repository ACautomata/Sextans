from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from psycopg_pool import AsyncConnectionPool
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.goal_budget import GoalMeter
from runtime.app.graph import ReActGraph
from runtime.app.llm import LangChainChatModel
from runtime.app.main import RuntimeApplication
from runtime.app.runner import RunOrchestrator
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType
from sextans.llm.provider import (
    LLMProvider,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    ProviderKind,
    ProviderSettings,
    ProviderStartupError,
    ScriptedEmbeddingProvider,
)
from test_auto_compaction_postgres import CompactionPostgresFixtures


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class TestLlmProviderRuntime:
    def make_request(self, text: str = "找适合高镍三元电解液的成膜添加剂") -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": text}]),
            request_id="req-1",
        )

    def sse_body(self, chunks: list[str]) -> str:
        lines = [
            "data: "
            + json.dumps(
                {"choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
            )
            + "\n\n"
            for piece in chunks
        ]
        lines.append(
            "data: "
            + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            + "\n\n"
        )
        lines.append("data: [DONE]\n\n")
        return "".join(lines)

    @pytest.mark.parametrize("mode", ["normal", "missing", "outage", "zero"])
    async def test_only_active_goal_calls_are_admitted_and_charged(self, mode):
        offline = mode == "outage"

        calls = []

        def handler(request):
            if request.url.host == "control":
                payload = json.loads(request.content)
                calls.append(payload)
                if "tokens" in payload and offline:
                    return httpx.Response(503)
                return httpx.Response(200, json={"used": 0, "budget": 100})
            calls.append("provider")
            body = self.sse_body(["结果"]).replace(
                "data: [DONE]",
                'data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":9}}\n\n'
                "data: [DONE]",
            )
            if mode == "zero":
                body = body.replace(
                    '"prompt_tokens":40,"completion_tokens":9',
                    '"prompt_tokens":0,"completion_tokens":0',
                )
            if mode == "missing":
                body = self.sse_body(["结果"])
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

        transport = httpx.MockTransport(handler)
        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000",
                "MODEL_NAME": "main-model",
            }
        )
        provider = LLMProvider(
            settings,
            OpenAICompatibleChatProvider(transport=transport),
            ScriptedEmbeddingProvider(),
        )
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
            pool = AsyncConnectionPool(
                CompactionPostgresFixtures.make_dsn("runtime_checkpoint"), open=False,
                kwargs={"autocommit": True},
            )
            await pool.open()
            async with pool.connection() as conn:
                await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
            meter = GoalMeter("http://control", "x" * 32, transport, pool)
            await meter.setup()
            runner = RunOrchestrator(
                graph,
                FakeEventWriter(),
                goal_meter=meter,
            )
            goal_id = str(uuid4())
            for status in ["running", "paused"]:
                request = self.make_request()
                request.goal = {"id": goal_id, "status": status}
                await runner.run(request, status)
            if offline:
                offline = False
                recovered = GoalMeter("http://control", "x" * 32, transport, pool)
                await recovered.replay()
                await recovered.replay()
        finally:
            await pool.close()
            await provider.aclose()
        admission = {"id": goal_id, "call_id": calls[1]["call_id"]}
        if mode == "outage":
            assert calls.count("provider") == 2
            assert calls[-1] == {**admission, "tokens": 49}
            assert calls.count(calls[-1]) == 4
            return
        assert calls == [
            {"id": goal_id, "for_model": True},
            admission,
            "provider",
            {**admission, "tokens": {"zero": 0, "missing": None}.get(mode, 49)},
            "provider",
        ]

    async def test_langchain_adapter_streams_scripted_provider_through_graph(self) -> None:
        settings = ProviderSettings.from_env(
            {"ALLOW_DEV_DEFAULTS": "true", "FAKE_LLM_DELAY_SECONDS": "0"}
        )
        provider = LLMProvider.from_settings(settings)
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
            writer = FakeEventWriter()
            await RunOrchestrator(graph, writer).run(self.make_request("测试消息"), "run-1")
        finally:
            await provider.aclose()

        completed = next(e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED)
        assert "测试消息" in completed[2]["content"][0]["text"]
        deltas = "".join(e[2]["delta"] for e in writer.events if e[1] == SSEEventType.MESSAGE_DELTA)
        assert deltas == completed[2]["content"][0]["text"]

    async def test_langchain_adapter_streams_openai_compatible_provider_through_graph(self) -> None:
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append({"url": str(request.url), "body": json.loads(request.content)})
            return httpx.Response(
                200,
                text=self.sse_body(["真实", "模型", "回复"]),
                headers={"Content-Type": "text/event-stream"},
            )

        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000",
                "MODEL_NAME": "main-model",
            }
        )
        provider = LLMProvider(
            settings,
            OpenAICompatibleChatProvider(transport=httpx.MockTransport(handler)),
            ScriptedEmbeddingProvider(),
        )
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
            writer = FakeEventWriter()
            await RunOrchestrator(graph, writer).run(self.make_request("你好"), "run-2")
        finally:
            await provider.aclose()

        completed = next(e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED)
        assert completed[2]["content"][0]["text"] == "真实模型回复"
        assert seen[0]["url"] == "http://vllm:8000/v1/chat/completions"
        assert seen[0]["body"]["model"] == "main-model"
        messages = seen[0]["body"]["messages"]
        assert messages[0]["role"] == "system"
        assert "分子筛查" in messages[0]["content"]
        assert messages[1:] == [{"role": "user", "content": "你好"}]

    def test_settings_load_llm_provider_from_env(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000",
                "MODEL_NAME": "main-model",
                "AUTO_REVIEW_MODEL": "review-model",
                "EMBEDDING_MODEL": "bge-m3",
            }
        )
        assert settings.llm.provider is ProviderKind.OPENAI_COMPATIBLE
        assert settings.llm.endpoint(ModelPurpose.AGENT_MAIN).model == "main-model"
        assert settings.llm.endpoint(ModelPurpose.AUTO_REVIEW).model == "review-model"
        assert settings.llm.endpoint(ModelPurpose.EMBEDDING).model == "bge-m3"

    def test_settings_dev_defaults_use_scripted_provider(self) -> None:
        settings = Settings.from_env(
            {"INTERNAL_JWT_SECRET": "secret", "ALLOW_DEV_DEFAULTS": "true"}
        )
        assert settings.llm.provider is ProviderKind.SCRIPTED

    async def test_readyz_reports_llm_and_embedding_checks(self) -> None:
        settings = Settings.from_env(
            {"INTERNAL_JWT_SECRET": "secret", "ALLOW_DEV_DEFAULTS": "true"}
        )
        runtime = RuntimeApplication(settings=settings)
        try:
            response = await runtime.readyz()
        finally:
            await runtime.aclose_llm()
        payload = json.loads(response.body)
        assert payload["checks"]["llm"] == "ok"
        assert payload["checks"]["embedding"] == "ok"

    async def test_readyz_reports_llm_error_when_endpoint_unreachable(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://127.0.0.1:1/v1",
                "LLM_CONNECTIVITY_TIMEOUT_SECONDS": "1",
            }
        )
        runtime = RuntimeApplication(settings=settings)
        try:
            response = await runtime.readyz()
        finally:
            await runtime.aclose_llm()
        payload = json.loads(response.body)
        assert payload["checks"]["llm"] == "error"
        assert payload["checks"]["embedding"] == "error"

    async def test_validate_llm_startup_raises_clear_error_for_unreachable_endpoint(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://127.0.0.1:1/v1",
                "LLM_CONNECTIVITY_TIMEOUT_SECONDS": "1",
            }
        )
        runtime = RuntimeApplication(settings=settings)
        try:
            with pytest.raises(ProviderStartupError) as exc_info:
                await runtime.validate_llm_startup()
        finally:
            await runtime.aclose_llm()
        message = str(exc_info.value)
        assert "agent_main" in message
        assert "embedding" in message
        assert "http://127.0.0.1:1/v1" in message


class TestLlmOutputReservation:
    async def test_llm_request_matches_context_budget_output_reservation(self) -> None:
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            lines = [
                "data: "
                + json.dumps(
                    {"choices": [{"index": 0, "delta": {"content": "好"}, "finish_reason": None}]}
                )
                + "\n\n",
                "data: "
                + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                + "\n\n",
                "data: [DONE]\n\n",
            ]
            return httpx.Response(
                200, text="".join(lines), headers={"Content-Type": "text/event-stream"}
            )

        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000",
                "MODEL_NAME": "main-model",
                "CONTEXT_WINDOW_TOKENS": "32000",
                "LLM_MAX_OUTPUT_TOKENS": "4096",
                "CONTEXT_MAX_TOKENS": "27904",
            }
        )
        budget = ContextBudget(
            max_tokens=settings.context_max_tokens,
            tool_output_max_chars=settings.tool_output_max_chars,
            window_tokens=settings.context_window_tokens,
            output_reserve_tokens=settings.llm.max_output_tokens,
        )
        provider = LLMProvider(
            settings.llm,
            OpenAICompatibleChatProvider(transport=httpx.MockTransport(handler)),
            ScriptedEmbeddingProvider(),
        )
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            graph = ReActGraph(
                model, checkpointer=InMemorySaver(), context_budget=budget
            ).compile()
            writer = FakeEventWriter()
            request = RuntimeRunRequest(
                session_id=uuid4(),
                tenant_id=uuid4(),
                user_id=uuid4(),
                stage="molecule",
                message=RuntimeMessage(
                    id=uuid4(), seq=1, content=[{"type": "text", "text": "你好"}]
                ),
                request_id="req-output-reserve",
            )
            await RunOrchestrator(graph, writer).run(request, "run-output-reserve")
        finally:
            await provider.aclose()

        assert seen[0]["max_tokens"] == 4096
        assert budget.output_reserve_tokens == 4096
        assert budget.max_tokens == 27904
        assert budget.window_tokens == 32000

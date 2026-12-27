from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from asgiref.sync import sync_to_async
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.graph import ReActGraph
from runtime.app.llm import LangChainChatModel
from runtime.app.runner import RunOrchestrator
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEvent, SSEEventType
from sextans.llm.provider import (
    LLMProvider,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    ProviderSettings,
    ScriptedEmbeddingProvider,
)


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class FakeRedis:
    def __init__(self) -> None:
        self.unread: dict[str, list[tuple[str, dict]]] = {}
        self.registry: dict[str, float] = {}

    def add(self, key: str, entry_id: str, fields: dict) -> None:
        self.unread.setdefault(key, []).append((entry_id, fields))
        self.registry[key] = float("inf")

    def zadd(self, name: str, mapping: dict[str, float]) -> int:
        self.registry.update(mapping)
        return len(mapping)

    def zremrangebyscore(self, name: str, min: float | str, max: float | str) -> int:
        return 0

    def zrangebyscore(self, name: str, min: float | str, max: float | str) -> list[str]:
        return list(self.registry)

    def zrem(self, name: str, *members: str) -> int:
        for member in members:
            self.registry.pop(member, None)
        return len(members)

    def exists(self, key: str) -> int:
        return int(key in self.registry)

    def xgroup_create(self, key: str, group: str, id: str = "0", mkstream: bool = False):
        return True

    def xreadgroup(self, group, consumer, streams, count=None, block=None):
        response = []
        for key in streams:
            entries = self.unread.pop(key, [])
            if entries:
                response.append((key, entries))
        return response

    def xautoclaim(self, key, group, consumer, min_idle_time, start_id="0-0", count=None):
        return ("0-0", [], [])

    def xack(self, key: str, group: str, *ids: str) -> int:
        return len(ids)


class MissingToolCallIdHandler:
    """OpenAI-compatible transport that omits every tool call id on every turn."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._tool_turns = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if self._is_tool_turn(body):
            calls = self._calls_for(self._tool_turns)
            self._tool_turns += 1
            if body.get("stream"):
                return self._sse_tool_response(calls)
            return httpx.Response(200, json=self._json_tool_payload(calls))
        if body.get("stream"):
            return self._sse_text_response("完成")
        return httpx.Response(200, json=self._json_text_payload("完成"))

    @staticmethod
    def _is_tool_turn(body: dict[str, Any]) -> bool:
        messages = body.get("messages") or []
        return bool(messages) and messages[-1].get("role") != "tool"

    @staticmethod
    def _calls_for(turn: int) -> list[dict[str, Any]]:
        if turn == 0:
            return [
                {
                    "type": "function",
                    "function": {"name": "search_compounds", "arguments": '{"query": "a"}'},
                },
                {
                    "type": "function",
                    "function": {"name": "get_compound", "arguments": '{"compound_id": "c1"}'},
                },
            ]
        return [
            {
                "type": "function",
                "function": {"name": "search_compounds", "arguments": '{"query": "b"}'},
            }
        ]

    @staticmethod
    def _sse_tool_response(calls: list[dict[str, Any]]) -> httpx.Response:
        lines: list[str] = []
        for index, call in enumerate(calls):
            function = call["function"]
            arguments = function["arguments"]
            midpoint = max(1, len(arguments) // 2)
            for part_index, piece in enumerate((arguments[:midpoint], arguments[midpoint:])):
                delta_call: dict[str, Any] = {
                    "index": index,
                    "type": "function",
                    "function": {"arguments": piece},
                }
                if part_index == 0:
                    delta_call["function"]["name"] = function["name"]
                chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"tool_calls": [delta_call]},
                            "finish_reason": None,
                        }
                    ]
                }
                lines.append(f"data: {json.dumps(chunk)}\n\n")
        final = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }
        lines.append(f"data: {json.dumps(final)}\n\n")
        lines.append("data: [DONE]\n\n")
        return httpx.Response(
            200,
            text="".join(lines),
            headers={"Content-Type": "text/event-stream"},
        )

    @staticmethod
    def _sse_text_response(text: str) -> httpx.Response:
        lines = [
            "data: "
            + json.dumps(
                {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
            )
            + "\n\n",
            "data: "
            + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            + "\n\n",
            "data: [DONE]\n\n",
        ]
        return httpx.Response(
            200,
            text="".join(lines),
            headers={"Content-Type": "text/event-stream"},
        )

    @staticmethod
    def _json_tool_payload(calls: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "model": "main-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None, "tool_calls": calls},
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }

    @staticmethod
    def _json_text_payload(text: str) -> dict[str, Any]:
        return {
            "model": "main-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }


class TestToolCallIdsAcrossTurns:
    def make_provider(self, handler: MissingToolCallIdHandler) -> LLMProvider:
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

    def make_request(self, session_id, tenant_id, user_id, text: str, request_id: str):
        return RuntimeRunRequest(
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": text}]
            ),
            request_id=request_id,
            active_skills=["molecule_screening"],
        )

    @staticmethod
    def tool_call_rows(session_id):
        return list(ToolCallRow.objects.using("session").filter(session_id=session_id))

    @staticmethod
    def audit_rows(tenant_id):
        return list(
            AuditLogRow.objects.using("session")
            .filter(tenant_id=tenant_id)
            .values_list("action", "detail")
        )

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_two_idless_provider_turns_stay_distinct_in_control_plane(self) -> None:
        session_id = uuid4()
        tenant_id = uuid4()
        user_id = uuid4()
        now = datetime.now(UTC)
        await sync_to_async(SessionRow.objects.using("session").create)(
            id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            kind="research_task",
            status="active",
            title="工具调用身份",
            created_at=now,
            updated_at=now,
        )
        handler = MissingToolCallIdHandler()
        provider = self.make_provider(handler)
        invoked: list[tuple[str, Any]] = []

        def search(args: dict[str, Any]) -> dict[str, Any]:
            invoked.append(("search_compounds", args["query"]))
            return {
                "ok": True,
                "query": args["query"],
                "items": [{"compound_id": f"hit-{args['query']}", "name": "候选"}],
            }

        def get_compound(args: dict[str, Any]) -> dict[str, Any]:
            invoked.append(("get_compound", args["compound_id"]))
            return {"ok": True, "compound_id": args["compound_id"], "name": "碳酸乙烯酯"}

        writer = FakeEventWriter()
        graph = ReActGraph(
            LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN)),
            tools={"search_compounds": search, "get_compound": get_compound},
            checkpointer=InMemorySaver(),
            events=writer,
        ).compile()
        orchestrator = RunOrchestrator(graph, writer)
        try:
            await orchestrator.run(
                self.make_request(session_id, tenant_id, user_id, "第一轮", "req-1"), "run-1"
            )
            await orchestrator.run(
                self.make_request(session_id, tenant_id, user_id, "第二轮", "req-2"), "run-2"
            )
        finally:
            await provider.aclose()

        assert invoked == [
            ("search_compounds", "a"),
            ("get_compound", "c1"),
            ("search_compounds", "b"),
        ]

        tool_events = [
            (event_type, data)
            for _session, event_type, data in writer.events
            if event_type
            in {
                SSEEventType.REVIEW_DECIDED,
                SSEEventType.TOOL_CALL_STARTED,
                SSEEventType.TOOL_CALL_COMPLETED,
            }
        ]
        by_type: dict[SSEEventType, list[dict[str, Any]]] = {}
        for event_type, data in tool_events:
            by_type.setdefault(event_type, []).append(data)
        for event_type in (
            SSEEventType.REVIEW_DECIDED,
            SSEEventType.TOOL_CALL_STARTED,
            SSEEventType.TOOL_CALL_COMPLETED,
        ):
            ids = [data["tool_call_id"] for data in by_type[event_type]]
            assert len(ids) == 3
            assert all(ids)
            assert len(set(ids)) == 3
        assert {data["tool_call_id"] for data in by_type[SSEEventType.REVIEW_DECIDED]} == {
            data["tool_call_id"] for data in by_type[SSEEventType.TOOL_CALL_STARTED]
        } == {data["tool_call_id"] for data in by_type[SSEEventType.TOOL_CALL_COMPLETED]}

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(session_id)}})
        messages = snapshot.values["messages"]
        ai_calls = {
            call["id"]: call["name"]
            for message in messages
            if isinstance(message, AIMessage)
            for call in message.tool_calls
        }
        tool_results = {
            message.tool_call_id: message.name
            for message in messages
            if isinstance(message, ToolMessage)
        }
        assert len(ai_calls) == 3
        assert all(ai_calls)
        assert tool_results == ai_calls

        first_followup = handler.requests[1]["messages"]
        sent_assistant = next(
            message for message in first_followup if message["role"] == "assistant"
        )
        assert [call["id"] for call in sent_assistant["tool_calls"]] == list(ai_calls)[:2]
        sent_tools = [message for message in first_followup if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in sent_tools] == list(ai_calls)[:2]
        assert [message["name"] for message in sent_tools] == ["search_compounds", "get_compound"]

        redis = FakeRedis()
        stream = f"session:{session_id}:events"
        for index, (event_type, data) in enumerate(tool_events):
            event = SSEEvent(
                id=f"event-{index}",
                type=event_type,
                session_id=str(session_id),
                data=data,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
            redis.add(stream, f"{index + 1}-0", {"event": event.model_dump_json()})
        consumer = EventConsumer(group="test-tool-call-ids", client=redis, claim_idle_ms=0)
        assert await sync_to_async(consumer.poll_once, thread_sensitive=True)(block_ms=0) == len(
            tool_events
        )

        rows = await sync_to_async(self.tool_call_rows)(session_id)
        assert len(rows) == 3
        assert all(row.status == "success" for row in rows)
        assert all(row.review_result == "allow" for row in rows)
        assert {row.tool_call_id for row in rows} == set(ai_calls)
        by_id = {row.tool_call_id: row for row in rows}
        for tool_call_id, tool_name in ai_calls.items():
            row = by_id[tool_call_id]
            assert row.tool_name == tool_name
            if tool_name == "search_compounds":
                assert row.output["items"][0]["compound_id"] in {"hit-a", "hit-b"}
            else:
                assert row.output["compound_id"] == "c1"

        audits = await sync_to_async(self.audit_rows)(tenant_id)
        reviewed_ids = [
            detail["tool_call_id"]
            for action, detail in audits
            if action == "tool_call.reviewed"
        ]
        completed_ids = [
            detail["tool_call_id"]
            for action, detail in audits
            if action == "tool_call.completed"
        ]
        assert len(reviewed_ids) == 3
        assert len(completed_ids) == 3
        assert set(reviewed_ids) == set(ai_calls)
        assert set(completed_ids) == set(ai_calls)

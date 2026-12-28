from __future__ import annotations

import asyncio
import socket
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import uvicorn
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from memory.application.hotnote.model import ActorIdentity
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexAggregate, MemoryIndexDraft
from memory.application.index.query import QueryMemoryIndex
from memory.application.index.raw import ReadIndexedRawRecord
from memory.application.index.use_case import MemoryIndexUseCase
from memory.config import Settings
from memory.main import MemoryApplication
from memory.server import MemoryMcpServer
from memory_fakes import (
    InMemoryHotNoteRepository,
    InMemoryIndexRepository,
    InMemoryRawReferences,
    InMemoryTaskAccess,
)
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.memory import MemoryEventTranslator
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
    TeammateBudget,
    TeammateRunRequest,
)
from sextans.contracts.memory import MemoryIndexReference
from test_memory_index_public import InMemoryRawArchive, InMemoryScopedQuery
from test_memory_public_mcp import LiveMemoryServer


class FakeEventWriter:
    def __init__(self) -> None:
        self.events = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class TestHotNoteRuntime:
    async def test_second_native_tool_turn_reads_explicit_note_without_implicit_injection(
        self,
    ) -> None:
        session_id = uuid4()
        tenant_id = uuid4()
        user_id = uuid4()

        secret = "runtime-live-memory-test-secret-0123456789"
        application = MemoryApplication(
            Settings(
                database_url="postgresql://unused:unused@localhost/unused",
                internal_jwt_secret=secret,
            ),
            repository=InMemoryHotNoteRepository(),
            access=InMemoryTaskAccess(tenant_id, session_id, user_id),
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(application.app, log_level="error"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        client = McpToolClient(
            McpServerConfig(
                name="memory",
                url=f"http://127.0.0.1:{port}/mcp",
                scope="mcp:memory",
                timeout_seconds=2,
                max_retries=0,
            ),
            secret,
        )
        try:
            discovered = await client.list_tools()
            tools = await McpToolRegistry([client], ToolCatalog.default()).discover()
            model = ScriptedToolModel(
                turns=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "memory_hot_note_read",
                                "args": {"session_id": str(session_id)},
                                "id": "first-read",
                            }
                        ],
                    ),
                    AIMessage(content="第一轮结束"),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "memory_hot_note_read",
                                "args": {"session_id": str(session_id)},
                                "id": "second-read",
                            }
                        ],
                    ),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "memory_hot_note_update",
                                "args": {
                                    "session_id": str(session_id),
                                    "expected_version": 0,
                                    "content": {
                                        "goal": "验证低温配方",
                                        "retrieval_manual": "SELECT template",
                                    },
                                },
                                "id": "update",
                            }
                        ],
                    ),
                    AIMessage(content="下一轮：使用目标 验证低温配方 与模板 SELECT template"),
                ]
            )
            writer = FakeEventWriter()
            graph = ReActGraph(
                model,
                tools=tools,
                checkpointer=InMemorySaver(),
                events=writer,
            ).compile()
            base = RuntimeRunRequest(
                session_id=session_id,
                tenant_id=tenant_id,
                user_id=user_id,
                message=RuntimeMessage(
                    id=uuid4(), seq=1, content=[{"type": "text", "text": "开始"}], request_id="one"
                ),
                request_id="one",
                role="member",
            )
            await RunOrchestrator(graph, writer).run(base, "run-one")
            snapshot = await graph.aget_state({"configurable": {"thread_id": str(session_id)}})
            assert all(
                "验证低温配方" not in str(message.content)
                for message in snapshot.values["messages"]
            )
            second = RuntimeRunRequest(
                session_id=session_id,
                tenant_id=tenant_id,
                user_id=user_id,
                message=RuntimeMessage(
                    id=uuid4(),
                    seq=2,
                    content=[{"type": "text", "text": "继续读取笔记"}],
                    request_id="two",
                ),
                request_id="two",
                role="member",
            )
            await RunOrchestrator(graph, writer).run(second, "run-two")
            updated = next(
                data
                for _, event_type, data in writer.events
                if event_type == SSEEventType.MEMORY_HOT_NOTE_UPDATED
            )
            assert updated["version"] == 1
            assert updated["note"]["content"]["goal"] == "验证低温配方"
            assert updated["provenance"] == "agent_summary"
            snapshot = await graph.aget_state({"configurable": {"thread_id": str(session_id)}})
            assert (
                snapshot.values["messages"][-1].content
                == "下一轮：使用目标 验证低温配方 与模板 SELECT template"
            )
            assert {tool.name for tool in discovered} >= {
                "memory_hot_note_read",
                "memory_hot_note_update",
            }
        finally:
            server.should_exit = True
            await serving

    def test_basic_prompt_has_usage_and_auto_injection_without_embedded_note(self) -> None:
        prompt = AgentPromptBuilder(SkillRegistry.default()).build(
            {"session_id": str(uuid4()), "active_skills": []}
        )
        assert "memory_hot_note_read" in prompt
        assert "memory_hot_note_update" in prompt
        assert "系统不会自动读取、总结或注入热点" not in prompt
        assert "自动注入" in prompt and "只读" in prompt
        assert "验证低温配方" not in prompt
        assert "当前目标：" not in prompt

    def test_declarative_index_event_is_versioned_and_hash_bound(self) -> None:

        identity = ActorIdentity(uuid4(), uuid4(), uuid4(), "member")
        reference = MemoryIndexReference(
            record_id=uuid4(),
            kind="tool_call.completed",
            sequence=3,
            sha256="a" * 64,
            role="member",
        )
        draft = MemoryIndexDraft.create("保留完整工具事实", "主助手摘要", ["核验"], (reference,))
        revision, event = MemoryIndexAggregate().append(
            identity=identity,
            session_id=identity.session_id,
            index_id=None,
            idempotency_key="index-event",
            draft=draft,
            now=datetime.now(UTC),
        )
        payload = {
            "ok": True,
            "index": revision.model_dump(mode="json"),
            "events": [event.model_dump(mode="json")],
        }
        translated = MemoryEventTranslator.index_update(payload)
        assert translated.index.index_id == revision.index_id
        assert translated.index.actor_id == "main"
        assert translated.events == (event,)
        assert MemoryEventTranslator.index_update({**payload, "events": []}) is None
        with pytest.raises(ValueError):
            MemoryEventTranslator.index_update(
                {**payload, "index": {**payload["index"], "content_sha256": "b" * 64}}
            )

    async def test_react_publishes_one_index_event_for_idempotent_tool_replay(self) -> None:

        session_id, tenant_id, user_id = uuid4(), uuid4(), uuid4()
        access = InMemoryTaskAccess(tenant_id, session_id, user_id)
        records = InMemoryRawReferences(tenant_id, session_id, user_id)
        raw = InMemoryRawArchive(records)
        record = raw.add("tool_call.completed", {"result": "已完成"})
        indexes = InMemoryIndexRepository()

        secret = "runtime-index-event-test-secret-0123456789"
        server = MemoryMcpServer(
            InMemoryHotNoteRepository(), access, Settings("postgresql://unused", secret)
        )
        server.bind_indexes(
            MemoryIndexUseCase(indexes, access, records),
            QueryMemoryIndex(InMemoryScopedQuery(indexes), access, MemoryAuthorization()),
            ReadIndexedRawRecord(indexes, raw, access, MemoryAuthorization()),
        )

        live = LiveMemoryServer(server.build().http_app(path="/mcp"))
        await live.start()
        try:
            client = McpToolClient(
                McpServerConfig(
                    name="memory",
                    url=f"{live.base_url}/mcp",
                    scope="mcp:memory",
                    timeout_seconds=2,
                    max_retries=0,
                ),
                secret,
            )
            tools = await McpToolRegistry([client], ToolCatalog.default()).discover()
            arguments = {
                "session_id": str(session_id),
                "idempotency_key": "one-index",
                "reason": "重要原始事实",
                "summary": "只保存语义摘要",
                "record_refs": [str(record.record_id)],
            }
            model = ScriptedToolModel(
                turns=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "memory_index_create",
                                "args": arguments,
                                "id": "create-index",
                            }
                        ],
                    ),
                    AIMessage(content="索引已建立"),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "memory_index_create",
                                "args": arguments,
                                "id": "replay-index",
                            }
                        ],
                    ),
                    AIMessage(content="幂等重试完成"),
                ]
            )
            writer = FakeEventWriter()
            graph = ReActGraph(
                model, tools=tools, checkpointer=InMemorySaver(), events=writer
            ).compile()
            for seq, request_id in ((1, "index-one"), (2, "index-two")):
                await RunOrchestrator(graph, writer).run(
                    RuntimeRunRequest(
                        session_id=session_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        message=RuntimeMessage(
                            id=uuid4(),
                            seq=seq,
                            content=[{"type": "text", "text": "主动记住这条事实"}],
                            request_id=request_id,
                        ),
                        request_id=request_id,
                        role="member",
                    ),
                    f"run-{seq}",
                )
            published = [
                data for _, kind, data in writer.events if kind == SSEEventType.MEMORY_INDEX_CREATED
            ]
            assert len(published) == 1
            assert published[0]["version"] == 1
            assert published[0]["provenance"] == "agent_summary"
            assert published[0]["index"]["summary"] == "只保存语义摘要"
            assert len(indexes.events) == 1
        finally:
            await live.stop()

    async def test_assigned_teammate_run_indexes_its_own_raw_fact_through_public_mcp(self) -> None:

        session_id, tenant_id, user_id, teammate_id = uuid4(), uuid4(), uuid4(), uuid4()
        actor_id = f"teammate:{teammate_id}"
        access = InMemoryTaskAccess(tenant_id, session_id, user_id)
        records = InMemoryRawReferences(tenant_id, session_id, user_id)
        raw = InMemoryRawArchive(records)
        record = raw.add("message.completed", {"text": "协作者完成的讨论"})
        stored = records.rows[record.record_id]
        records.rows[record.record_id] = stored.__class__(
            **{**stored.__dict__, "actor_kind": "teammate", "actor_id": actor_id}
        )
        indexes = InMemoryIndexRepository()
        secret = "teammate-memory-index-test-secret-0123456789"
        server = MemoryMcpServer(
            InMemoryHotNoteRepository(), access, Settings("postgresql://unused", secret)
        )
        server.bind_indexes(
            MemoryIndexUseCase(indexes, access, records),
            QueryMemoryIndex(InMemoryScopedQuery(indexes), access, MemoryAuthorization()),
            ReadIndexedRawRecord(indexes, raw, access, MemoryAuthorization()),
        )

        live = LiveMemoryServer(server.build().http_app(path="/mcp"))
        await live.start()
        try:
            client = McpToolClient(
                McpServerConfig(
                    name="memory",
                    url=f"{live.base_url}/mcp",
                    scope="mcp:memory",
                    timeout_seconds=2,
                    max_retries=0,
                ),
                secret,
            )
            tools = await McpToolRegistry([client], ToolCatalog.default()).discover()
            arguments = {
                "session_id": str(session_id),
                "idempotency_key": "teammate-index",
                "reason": "协作者讨论是后续决策依据",
                "summary": "协作者自己的事实",
                "record_refs": [str(record.record_id)],
            }
            writer = FakeEventWriter()
            graph = ReActGraph(
                ScriptedToolModel(
                    turns=[
                        AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "memory_index_create",
                                    "args": arguments,
                                    "id": "teammate-create",
                                }
                            ],
                        ),
                        AIMessage(content="协作者索引完成"),
                    ]
                ),
                tools=tools,
                checkpointer=InMemorySaver(),
                events=writer,
            ).compile()
            request = TeammateRunRequest(
                research_task_id=session_id,
                teammate_id=teammate_id,
                actor_id=actor_id,
                tenant_id=tenant_id,
                user_id=user_id,
                role="member",
                name="调查员",
                task="索引自己的讨论",
                tools=["memory_index_create"],
                context_refs=[],
                budget=TeammateBudget(max_tool_calls=2),
                run_id="teammate-memory-run",
                request_id="teammate-memory-request",
            )

            await TeammateRunCoordinator(RunOrchestrator(graph, writer)).execute(request)
            index = next(iter(indexes.rows.values()))
            assert index.actor_id == actor_id
            assert index.actor_kind == "teammate"
            assert index.user_id == user_id
            published = next(
                data for _, kind, data in writer.events if kind == SSEEventType.MEMORY_INDEX_CREATED
            )
            assert published["actor_id"] == actor_id
            assert published["index"]["actor_kind"] == "teammate"
        finally:
            await live.stop()

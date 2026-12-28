"""#126 acceptance through public service seams with a deterministic scripted model.

The MCP domain services, Control Plane ASGI app, memory MCP, archive API and
event objects are exercised at their real HTTP/application boundaries. The
scripted tool model is intentionally deterministic test input; these tests do
not measure real-LLM quality or behavior.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.db.archive.repository import DjangoRawArchiveRepository
from adapter.db.session.models import Session
from asgiref.sync import sync_to_async
from compound.config import Settings as CompoundSettings
from compound.main import CompoundLibraryApplication
from config.asgi import application as control_plane
from django.test import Client
from formulation.config import Settings as FormulationSettings
from formulation.main import FormulationApplication
from knowledge.config import RetrievalSettings, ServerSettings
from knowledge.config import Settings as KnowledgeSettings
from knowledge.main import KnowledgeApplication
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from memory.config import Settings as MemorySettings
from memory.main import MemoryApplication
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.adapter import DjangoArchiveRecorder
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from runtime.app.tools import ToolContext
from sextans.contracts import (
    CorpusVisibility,
    MemoryIndexSuggestion,
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
    ToolResultEnvelope,
)
from templates.config import Settings as TemplateSettings
from templates.main import TemplateApplication
from test_collaboration_mcp import LiveHttpService
from test_formulation_runtime import FakeFormulationRepository
from test_material_runtime import FakeTemplateRepository
from test_mcp_http import (
    TENANT_A,
    ConstantEmbedder,
    InMemoryCompoundRepository,
    InMemoryKnowledgeRepository,
    LiveServer,
)
from testsupport.rbac_fixtures import tenants, users

from services.control_plane_test_database import ControlPlaneTestDatabase

SECRET = "issue126-runtime-acceptance-secret"
INITIAL_COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.20},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.35},
    {"name": "碳酸丙烯酯", "role": "solvent", "ratio": 0.25},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.15},
]
REVISED_COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.25},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.40},
    {"name": "碳酸丙烯酯", "role": "solvent", "ratio": 0.15},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.15},
]


class TenantKnowledgeRepository:
    """Knowledge repository exposing one tenant-visible corpus for acceptance runs."""

    def __init__(self) -> None:
        inner = InMemoryKnowledgeRepository()
        corpus = replace(inner.corpus, visibility=CorpusVisibility.TENANT, allowed_roles=())
        inner.corpus = corpus
        inner.retrieved = [replace(item, corpus=corpus) for item in inner.retrieved]
        self._inner = inner

    async def list_corpora(self, tenant_id, role):
        return await self._inner.list_corpora(tenant_id, role)

    async def search(
        self, tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity=0.0
    ):
        return await self._inner.search(
            tenant_id, role, criteria, query_embedding, candidate_limit, min_similarity
        )

    async def get_passage(self, tenant_id, role, passage_id):
        return await self._inner.get_passage(tenant_id, role, passage_id)

    async def record_retrieval(self, entry) -> None:
        await self._inner.record_retrieval(entry)


class RecordingEvents:
    def __init__(self) -> None:
        self.items: list[tuple[SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.items.append((event_type, data))
        return str(len(self.items))






class LongResultTool:
    def __init__(self, envelope: dict[str, Any]) -> None:
        self._envelope = envelope
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        self.calls.append(args)
        return self._envelope


class TestIssue126RuntimeAcceptance:
    def one(self, name: str, args: dict[str, Any], call_id: str) -> AIMessage:
        return AIMessage(
            content="",
            tool_calls=[{"name": name, "args": args, "id": call_id}],
        )

    @pytest.fixture
    async def domain_mcp_tools(self):
        tenant_id = UUID(TENANT_A)
        compound_app = CompoundLibraryApplication(
            CompoundSettings(
                database_url="postgresql://unused:unused@localhost:5432/unused",
                internal_jwt_secret=SECRET,
                required_scope="mcp:compound",
            ),
            repository=InMemoryCompoundRepository(),
        )
        knowledge_app = KnowledgeApplication(
            KnowledgeSettings(
                database_url="postgresql://unused:unused@localhost:5432/unused",
                internal_jwt_secret=SECRET,
                llm=KnowledgeSettings.from_env().llm,
                server=ServerSettings(required_scope="mcp:knowledge"),
                retrieval=RetrievalSettings(fallback_enabled=False),
            ),
            repository=TenantKnowledgeRepository(),
            embedder=ConstantEmbedder(),
            rewriter=None,
        )
        formulation_app = FormulationApplication(
            FormulationSettings(
                database_url="postgresql://unused:unused@localhost:5432/unused",
                internal_jwt_secret=SECRET,
                required_scope="mcp:formulation",
            ),
            repository=FakeFormulationRepository(tenant_id),
        )
        template_app = TemplateApplication(
            TemplateSettings(
                database_url="postgresql://unused:unused@localhost:5432/unused",
                internal_jwt_secret=SECRET,
                required_scope="mcp:templates",
            ),
            repository=FakeTemplateRepository(tenant_id),
        )
        services = [
            ("compound", "mcp:compound", compound_app.app),
            ("knowledge", "mcp:knowledge", knowledge_app.app),
            ("formulation", "mcp:formulation", formulation_app.app),
            ("templates", "mcp:templates", template_app.app),
        ]
        started: list[LiveServer] = []
        clients: dict[str, McpToolClient] = {}
        try:
            for name, scope, app in services:
                server = LiveServer(app)
                await server.start()
                started.append(server)
                clients[name] = McpToolClient(
                    McpServerConfig(
                        name=name,
                        url=f"{server.base_url}/mcp",
                        scope=scope,
                        timeout_seconds=10.0,
                        max_retries=0,
                    ),
                    SECRET,
                )
            yield clients
        finally:
            for server in reversed(started):
                await server.stop()

    async def test_research_task_combines_all_domains_and_revises_plan_without_handoff(self, 
        domain_mcp_tools: dict[str, McpToolClient],
    ) -> None:
        session_id = uuid4()
        tools = {
            "search_knowledge": McpTool(domain_mcp_tools["knowledge"], "search_knowledge"),
            "search_compounds": McpTool(domain_mcp_tools["compound"], "search_compounds"),
            "validate_formulation": McpTool(
                domain_mcp_tools["formulation"], "validate_formulation"
            ),
            "render_experiment_plan": McpTool(
                domain_mcp_tools["templates"], "render_experiment_plan"
            ),
        }
        scripted_turns = [
                self.one("search_knowledge", {"query": "成膜添加剂"}, "call-literature-1"),
                self.one("search_compounds", {"query": "丙烷"}, "call-molecule-1"),
                self.one(
                    "validate_formulation",
                    {
                        "components": INITIAL_COMPONENTS,
                        "process_params": {
                            "temperature_c": 45,
                            "water_content_ppm": 12,
                            "flash_point_c": 30,
                        },
                        "name": "初始配方 A",
                    },
                    "call-formulation-1",
                ),
                self.one(
                    "render_experiment_plan",
                    {
                        "template_id": "electrolyte_preparation",
                        "params": {
                            "formulation_name": "初始配方 A",
                            "components": INITIAL_COMPONENTS,
                            "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                        },
                    },
                    "call-material-1",
                ),
                AIMessage(content="初版：文献、分子、配方校验与实验计划已组合完成"),
                self.one(
                    "search_knowledge", {"query": "碳酸丙烯酯 限制"}, "call-literature-2"
                ),
                self.one(
                    "validate_formulation",
                    {
                        "components": REVISED_COMPONENTS,
                        "process_params": {
                            "temperature_c": 40,
                            "water_content_ppm": 10,
                            "flash_point_c": 30,
                        },
                        "name": "修订配方 A",
                    },
                    "call-formulation-2",
                ),
                self.one(
                    "render_experiment_plan",
                    {
                        "template_id": "electrolyte_preparation",
                        "params": {
                            "formulation_name": "修订配方 A",
                            "components": REVISED_COMPONENTS,
                            "process_params": {"temperature_c": 40, "water_content_ppm": 10},
                        },
                    },
                    "call-material-2",
                ),
                AIMessage(content="已按新约束修订配方校验与实验计划"),
        ]
        observed_model_calls: list[tuple[str, list[str]]] = []

        def observe_model(messages, index, thread_id):
            human_messages = [
                str(message.content) for message in messages if isinstance(message, HumanMessage)
            ]
            observed_model_calls.append((thread_id, human_messages))
            if index < len(scripted_turns):
                return scripted_turns[index]
            return AIMessage(content="（脚本结束）")

        model = ScriptedToolModel(turn_builder=observe_model)
        events = RecordingEvents()
        graph = ReActGraph(
            model,
            tools=tools,
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=events,
            archive=InMemoryArchiveRecorder(),
            context_budget=ContextBudget(max_tokens=200000, tool_output_max_chars=12000),
        ).compile()
        orchestrator = RunOrchestrator(graph, events, skills=SkillRegistry.default())
        base_request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=UUID(TENANT_A),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "自由组合文献、分子、配方与材料工具"}],
            ),
            request_id="request-free-1",
            role="member",
            active_skills=[
                "literature_search",
                "molecule_screening",
                "formulation_rules",
                "material_writing",
            ],
        )
        await orchestrator.run(base_request, "run-free-1")
        followup = base_request.model_copy(
            update={
                "message": RuntimeMessage(
                    id=uuid4(),
                    seq=2,
                    content=[
                        {
                            "type": "text",
                            "text": (
                                "碳酸丙烯酯超过 0.20 限制，增加闪点约束，请反向修订配方与实验计划"
                            ),
                        }
                    ],
                ),
                "request_id": "request-free-2",
            }
        )
        await orchestrator.run(followup, "run-free-2")

        completed = [
            data
            for event_type, data in events.items
            if event_type == SSEEventType.TOOL_CALL_COMPLETED
        ]
        assert [item["tool_call_id"] for item in completed] == [
            "call-literature-1",
            "call-molecule-1",
            "call-formulation-1",
            "call-material-1",
            "call-literature-2",
            "call-formulation-2",
            "call-material-2",
        ]
        assert [item["status"] for item in completed] == ["success"] * 7
        literature = completed[0]["output"]
        assert literature["passages"][0]["identifier"] == "SOP-EL-001"
        molecule = completed[1]["output"]
        assert molecule["items"][0]["name"] == "1,3-丙烷磺酸内酯"
        assert completed[2]["output"]["passed"] is False
        assert completed[2]["output"]["report"]["errors"] >= 1
        assert completed[2]["output"].get("artifact_card") is None
        first_plan = completed[3]["output"]["artifact_card"]
        assert first_plan["artifact_type"] == "experiment_plan"
        assert any(
            section["title"] == "质量检验" for section in first_plan["payload"]["sections"]
        )
        assert completed[4]["output"]["passages"][0]["identifier"] == "SOP-EL-001"
        assert completed[5]["output"]["passed"] is True
        assert completed[5]["output"]["report"]["errors"] == 0
        revised_plan = completed[6]["output"]["artifact_card"]
        assert revised_plan["title"] != first_plan["title"]
        revised_materials = {
            item["name"]: item for item in revised_plan["payload"]["bill_of_materials"]
        }
        assert revised_materials["碳酸丙烯酯"]["ratio"] == 0.15

        created = [
            data for event_type, data in events.items if event_type == SSEEventType.ARTIFACT_CREATED
        ]
        assert len(created) == 2
        assert created[0]["title"] != created[1]["title"]
        assert created[0]["artifact_type"] == created[1]["artifact_type"] == "experiment_plan"
        assert all(
            "handoff" not in event_type.value.lower() for event_type, _ in events.items
        )
        assert observed_model_calls
        assert {thread_id for thread_id, _ in observed_model_calls} == {str(session_id)}
        assert observed_model_calls[-1][1] == [
            "自由组合文献、分子、配方与材料工具",
            "碳酸丙烯酯超过 0.20 限制，增加闪点约束，请反向修订配方与实验计划",
        ]

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_large_tool_result_is_recovered_verbatim_through_hot_note_index_and_raw_mcp(self, 
        settings,
    ) -> None:
        member = await sync_to_async(
            lambda: users.create(tenant=tenants.create(), password="secret"), thread_sensitive=True
        )()
        task_id = uuid4()
        await sync_to_async(Session.objects.using("session").create, thread_sensitive=True)(
            id=task_id,
            tenant_id=member.tenant_id,
            user_id=member.id,
            kind="research_task",
            status="active",
            title="长结果记忆找回验收",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        secret = settings.INTERNAL_JWT_SECRET
        db = settings.DATABASES["default"]
        memory_url = (
            f"postgresql://{ControlPlaneTestDatabase.memory_role}:"
            f"{ControlPlaneTestDatabase.memory_role_password}"
            f"@{db['HOST']}:{db['PORT']}/{db['NAME']}"
        )
        cp = LiveHttpService(control_plane, lifespan="off")
        started: list[LiveHttpService] = []
        try:
            await cp.start()
            started.append(cp)
            memory = LiveHttpService(
                MemoryApplication(
                    MemorySettings(
                        database_url=memory_url,
                        internal_jwt_secret=secret,
                        control_plane_url=cp.base_url,
                    )
                ).app
            )
            await memory.start()
            started.append(memory)
            memory_client = McpToolClient(
                McpServerConfig(
                    name="memory",
                    url=f"{memory.base_url}/mcp",
                    scope="mcp:memory",
                    timeout_seconds=10.0,
                    max_retries=0,
                ),
                secret,
            )
            context = ToolContext(
                tenant_id=str(member.tenant_id),
                user_id=str(member.id),
                session_id=str(task_id),
                request_id="issue126-memory",
                tool_call_id="issue126-memory",
                role="member",
            )
            memory_tools = {
                name: McpTool(memory_client, name)
                for name in (
                    "memory_hot_note_read",
                    "memory_hot_note_update",
                    "memory_index_create",
                    "memory_index_query",
                    "memory_raw_record_read",
                )
            }
            long_report = "原始结果-" + ("完整数据" * 4000)
            suggestion_id = uuid4()
            suggestion = MemoryIndexSuggestion(
                suggestion_id=suggestion_id,
                reason="保留可复现的长结果原始依据",
                summary="超过 prompt 预算的确定性工具结果",
                tags=["properties", "deterministic"],
                operation={"tool_name": "search_compounds"},
            )
            envelope = ToolResultEnvelope.wrap(
                {"ok": True, "report": long_report, "passed": True}, [suggestion]
            ).model_dump(mode="json")
            long_tool = LongResultTool(envelope)
            state = {"result_record_id": ""}
            raw_read_call = {"index_id": "", "record_id": ""}
            observed_model_messages: list[list[Any]] = []
            model_threads: set[str] = set()

            def turn_builder(messages, index, thread_id):
                observed_model_messages.append(list(messages))
                model_threads.add(thread_id)
                last_human = max(
                    i for i, message in enumerate(messages) if isinstance(message, HumanMessage)
                )
                current = messages[last_human:]
                human_text = str(messages[last_human].content)
                tool_payloads: list[dict[str, Any]] = []
                for message in current:
                    if isinstance(message, ToolMessage):
                        try:
                            parsed = json.loads(str(message.content))
                        except ValueError:
                            parsed = {"raw": str(message.content)}
                        tool_payloads.append(
                            parsed if isinstance(parsed, dict) else {"raw": parsed}
                        )
                if human_text == "读取完整实验数据":
                    if not tool_payloads:
                        return self.one(
                            "search_compounds", {"query": "全部记录"}, "call-large"
                        )
                    return AIMessage(content="已读取完整实验数据")
                if len(tool_payloads) == 0:
                    return self.one(
                        "memory_hot_note_read", {"session_id": str(task_id)}, "call-note-read-1"
                    )
                if len(tool_payloads) == 1:
                    return self.one(
                        "memory_index_create",
                        {
                            "session_id": str(task_id),
                            "idempotency_key": f"memory-suggestion:{suggestion_id}",
                            "reason": "显式接受长结果索引建议",
                            "summary": "可通过受限只读 SQL 找回长结果",
                            "tags": ["properties", "deterministic"],
                            "record_refs": [state["result_record_id"]],
                        },
                        "call-index-create",
                    )
                if len(tool_payloads) == 2:
                    return self.one(
                        "memory_hot_note_update",
                        {
                            "session_id": str(task_id),
                            "expected_version": 0,
                            "content": {
                                "goal": "找回超过 12000 字符的原始工具结果",
                                "sql_templates": [
                                    "SELECT index_id, reason, summary FROM memory_index "
                                    f"WHERE record_id = '{state['result_record_id']}'"
                                ],
                            },
                        },
                        "call-note-update",
                    )
                if len(tool_payloads) == 3:
                    return self.one(
                        "memory_hot_note_read", {"session_id": str(task_id)}, "call-note-read-2"
                    )
                if len(tool_payloads) == 4:
                    note = tool_payloads[-1]["note"]
                    template = note["content"]["sql_templates"][0]
                    return self.one(
                        "memory_index_query",
                        {"session_id": str(task_id), "sql": template},
                        "call-index-query",
                    )
                if len(tool_payloads) == 5:
                    rows = tool_payloads[-1]["rows"]
                    assert rows, tool_payloads[-1]
                    raw_read_call["index_id"] = rows[0]["index_id"]
                    raw_read_call["record_id"] = state["result_record_id"]
                    return self.one(
                        "memory_raw_record_read",
                        {
                            "session_id": str(task_id),
                            "index_id": raw_read_call["index_id"],
                            "record_id": raw_read_call["record_id"],
                        },
                        "call-raw-read",
                    )
                return AIMessage(content="已通过热点 SQL 模板、索引和原始记录工具找回完整结果")

            model = ScriptedToolModel(turn_builder=turn_builder)
            events = RecordingEvents()
            archive = DjangoArchiveRecorder(DjangoRawArchiveRepository())
            graph = ReActGraph(
                model,
                tools={"search_compounds": long_tool, **memory_tools},
                checkpointer=InMemorySaver(),
                skills=SkillRegistry.default(),
                catalog=ToolCatalog.default(),
                events=events,
                archive=archive,
                context_budget=ContextBudget(max_tokens=200000, tool_output_max_chars=12000),
            ).compile()
            orchestrator = RunOrchestrator(graph, events, archive=archive)
            first = RuntimeRunRequest(
                session_id=task_id,
                tenant_id=member.tenant_id,
                user_id=member.id,
                session_kind="research_task",
                message=RuntimeMessage(
                    id=uuid4(), seq=1, content=[{"type": "text", "text": "读取完整实验数据"}]
                ),
                request_id="request-large-1",
                role="member",
                active_skills=["molecule_screening"],
            )
            await orchestrator.run(first, "run-large-1")

            def read_public_archive():
                client = Client()
                users.login(client, member)
                listed = client.get(f"/api/sessions/{task_id}/raw-records")
                assert listed.status_code == 200, listed.content
                body = listed.json()
                result = next(
                    record
                    for record in body["records"]
                    if record["kind"] == "tool.result"
                    and isinstance(record["payload"], dict)
                    and record["payload"].get("tool_call_id") == "call-large"
                )
                detail = client.get(f"/api/sessions/{task_id}/raw-records/{result['id']}")
                raw = client.get(f"/api/sessions/{task_id}/raw-records/{result['id']}/raw")
                return body, result, detail, raw

            archive_body, result_record, detail_response, raw_response = await sync_to_async(
                read_public_archive, thread_sensitive=True
            )()
            assert archive_body["status"]["archive"] == "complete"
            assert detail_response.status_code == 200
            assert raw_response.status_code == 200
            assert raw_response.content.decode("utf-8") == result_record["payload_text"]
            assert detail_response.json()["record"]["sha256"] == result_record["sha256"]
            assert len(result_record["payload_text"]) > 12000
            assert long_report in result_record["payload_text"]
            assert result_record["sha256"] == hashlib.sha256(
                result_record["payload_text"].encode("utf-8")
            ).hexdigest()
            assert result_record["payload"]["output"]["data"]["report"] == long_report
            assert any(record["kind"] == "mcp.declaration" for record in archive_body["records"])
            state["result_record_id"] = result_record["id"]

            suggested = [
                data
                for event_type, data in events.items
                if event_type == SSEEventType.MEMORY_INDEX_SUGGESTED
            ]
            assert len(suggested) == 1
            assert suggested[0]["state"] == "pending"
            assert result_record["id"] in suggested[0]["raw_record_refs"]
            prompt_result = next(
                message
                for model_messages in observed_model_messages
                for message in model_messages
                if isinstance(message, ToolMessage) and message.tool_call_id == "call-large"
            )
            assert len(prompt_result.content) <= 12000
            truncated = json.loads(prompt_result.content)
            assert truncated["truncated"] is True
            assert long_report not in prompt_result.content
            declaration_refs = truncated["mcp_declarations"][0]["raw_record_refs"]
            assert result_record["id"] in declaration_refs

            before_note = await memory_client.call_tool(
                "memory_hot_note_read", {"session_id": str(task_id)}, context
            )
            assert before_note["version"] == 0
            assert before_note["note"] is None
            before_query = await memory_client.call_tool(
                "memory_index_query",
                {
                    "session_id": str(task_id),
                    "sql": "SELECT index_id, reason, summary FROM memory_index "
                    f"WHERE record_id = '{result_record['id']}'",
                },
                context,
            )
            assert before_query["rows"] == []

            second = first.model_copy(
                update={
                    "message": RuntimeMessage(
                        id=uuid4(),
                        seq=2,
                        content=[
                            {
                                "type": "text",
                                "text": "请通过热点笔记、记忆索引和原始记录工具找回完整结果",
                            }
                        ],
                    ),
                    "request_id": "request-large-2",
                }
            )
            await orchestrator.run(second, "run-large-2")

            accepted = [
                data
                for event_type, data in events.items
                if event_type == SSEEventType.MEMORY_INDEX_DECIDED
            ]
            assert accepted and accepted[0]["state"] == "accepted"
            assert accepted[0]["suggestion_id"] == str(suggestion_id)
            hot_notes = [
                data
                for event_type, data in events.items
                if event_type == SSEEventType.MEMORY_HOT_NOTE_UPDATED
            ]
            assert hot_notes and hot_notes[0]["version"] == 1
            index_events = [
                data
                for event_type, data in events.items
                if event_type.value == "memory.index.created"
            ]
            assert index_events and index_events[0]["version"] == 1
            completed = {
                data["tool_call_id"]: data
                for event_type, data in events.items
                if event_type == SSEEventType.TOOL_CALL_COMPLETED
            }
            raw_read = completed["call-raw-read"]["output"]["record"]
            assert raw_read["content_json"]["output"]["data"]["report"] == long_report
            assert raw_read["content"] == result_record["payload_text"]
            assert raw_read["sha256"] == result_record["sha256"]
            assert raw_read["integrity_verified"] is True
            assert (
                hashlib.sha256(raw_read["content"].encode("utf-8")).hexdigest()
                == raw_read["sha256"]
            )
            assert model_threads == {str(task_id)}
            query_started = [
                data
                for event_type, data in events.items
                if event_type == SSEEventType.TOOL_CALL_STARTED
                and data.get("tool_call_id") == "call-index-query"
            ]
            assert query_started
            assert (
                query_started[0]["input"]["sql"]
                == hot_notes[0]["note"]["content"]["sql_templates"][0]
            )

            replay = await memory_client.call_tool(
                "memory_index_create",
                {
                    "session_id": str(task_id),
                    "idempotency_key": f"memory-suggestion:{suggestion_id}",
                    "reason": "显式接受长结果索引建议",
                    "summary": "可通过受限只读 SQL 找回长结果",
                    "tags": ["properties", "deterministic"],
                    "record_refs": [state["result_record_id"]],
                },
                context,
            )
            assert replay["ok"] is True
            assert replay["index"]["index_id"] == index_events[0]["index_id"]
            assert replay["events"] == []
            assert len(long_tool.calls) == 1
        finally:
            for service in reversed(started):
                await service.stop()

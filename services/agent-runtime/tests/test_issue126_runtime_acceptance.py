"""#126 acceptance through public service seams with a deterministic scripted model.

The MCP domain services, Control Plane ASGI app, built-in memory tools, archive
API and event objects are exercised at their real HTTP/application boundaries. The
scripted tool model is intentionally deterministic test input; these tests do
not measure real-LLM quality or behavior.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
from compound.config import Settings as CompoundSettings
from compound.main import CompoundLibraryApplication
from formulation.config import Settings as FormulationSettings
from formulation.main import FormulationApplication
from knowledge.config import RetrievalSettings, ServerSettings
from knowledge.config import Settings as KnowledgeSettings
from knowledge.main import KnowledgeApplication
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    CorpusVisibility,
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
)
from templates.config import Settings as TemplateSettings
from templates.main import TemplateApplication
from test_formulation_runtime import FakeFormulationRepository
from test_material_runtime import FakeTemplateRepository
from test_mcp_http import (
    TENANT_A,
    ConstantEmbedder,
    InMemoryCompoundRepository,
    InMemoryKnowledgeRepository,
    LiveServer,
)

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


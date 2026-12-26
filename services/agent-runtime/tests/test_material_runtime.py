from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import uvicorn
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.config import Settings
from runtime.app.demo import DemoScript
from runtime.app.graph import ReActGraph
from runtime.app.handoff.consumer import HandoffConsumer, RuntimeHandoffInitializer
from runtime.app.llm import ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    ExperimentPlanPayload,
    HandoffConfirmedEvent,
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
)
from templates.application.template.seed import TemplateSeedLoader
from templates.config import Settings as TemplateSettings
from templates.main import TemplateApplication

SEED_DIR = (
    Path(__file__).resolve().parents[2]
    / "mcp"
    / "experiment-templates"
    / "src"
    / "templates"
    / "seed"
    / "templates"
)
TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
MATERIAL_SKILLS = ["material_writing"]
COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
]


class TemplateListInvoker:
    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": "1",
            "items": [{"template_id": "electrolyte_preparation", "version": 2}],
            "total": 1,
            "summary": "共 1 个可用实验模板",
        }


class TemplateRenderInvoker:
    def __init__(self, artifact_card: dict[str, Any]) -> None:
        self.artifact_card = artifact_card

    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": "1",
            "template_id": "electrolyte_preparation",
            "template_name": "电解液配制实验方案",
            "template_version": 2,
            "artifact_card": self.artifact_card,
            "summary": self.artifact_card["summary"],
        }


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class FakeTemplateRepository:
    """In-memory template repository seeded from the bundled versioned YAML files."""

    def __init__(self, tenant_id: UUID = TENANT_ID) -> None:
        self.templates = TemplateSeedLoader.load(SEED_DIR, tenant_id)

    async def list_templates(self, tenant_id: UUID):
        return [item for item in self.templates if item.tenant_id == tenant_id]

    async def get_active_template(self, tenant_id: UUID, name: str, version: int):
        for item in self.templates:
            if (
                item.tenant_id == tenant_id
                and item.name == name
                and item.version == version
                and item.active
            ):
                return item
        return None

    async def get_latest_active_template(self, tenant_id: UUID, name: str):
        matches = [
            item
            for item in self.templates
            if item.tenant_id == tenant_id and item.name == name and item.active
        ]
        return max(matches, key=lambda item: item.version) if matches else None

    async def upsert_templates(self, tenant_id, templates) -> int:
        return len(templates)

    async def ping(self) -> bool:
        return True


class TestMaterialRuntime:
    def test_settings_and_registry_include_templates_mcp_and_material_capability(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "scripted",
                "MCP_TEMPLATES_URL": "http://experiment-templates:8006/mcp",
                "MCP_TEMPLATES_SCOPE": "mcp:templates",
            }
        )
        assert settings.mcp_templates_url == "http://experiment-templates:8006/mcp"
        assert settings.mcp_templates_scope == "mcp:templates"

        application = RuntimeApplication()
        registry = application.build_mcp_registry(ToolCatalog.default())
        assert "templates" in registry.server_names
        templates_client = registry._clients["templates"]  # noqa: SLF001
        assert templates_client.config.scope == "mcp:templates"

        skills = SkillRegistry.default()
        skills.validate_bound_tools(ToolCatalog.default())
        assert skills.default_for_stage("material") == tuple(MATERIAL_SKILLS)
        writing = skills.get("material_writing")
        assert writing is not None
        assert writing.name == "实验材料撰写"
        assert set(writing.bound_tools) == {"list_templates", "render_experiment_plan"}
        assert skills.tools_for(MATERIAL_SKILLS) == {
            "list_templates",
            "render_experiment_plan",
        }

    def test_material_demo_script_lists_templates_then_renders_plan(self) -> None:
        turns = DemoScript.material_turns()
        names = [call["name"] for turn in turns if turn.tool_calls for call in turn.tool_calls]
        assert names == ["list_templates", "render_experiment_plan"]
        render_args = turns[1].tool_calls[0]["args"]
        assert render_args["template_id"] == "electrolyte_preparation"
        assert render_args["params"]["formulation_name"]
        assert len(render_args["params"]["components"]) == 4
        assert render_args["params"]["process_params"]["water_content_ppm"] == 12
        assert turns[-1].content

    async def test_material_stage_graph_renders_and_publishes_experiment_plan_artifact(
        self,
    ) -> None:
        template = next(
            item
            for item in TemplateSeedLoader.load(SEED_DIR, TENANT_ID)
            if item.name == "electrolyte_preparation" and item.version == 2
        )
        plan = template.render(
            {
                "formulation_name": "高镍三元电解液候选配方 A",
                "components": COMPONENTS,
                "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                "batch_size_g": 100,
            }
        )
        card = template.to_artifact_card(plan).model_dump(mode="json")

        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "list_templates", "args": {}, "id": "call-list"}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "render_experiment_plan",
                            "args": {
                                "template_id": "electrolyte_preparation",
                                "params": {
                                    "formulation_name": "高镍三元电解液候选配方 A",
                                    "components": COMPONENTS,
                                    "process_params": {"temperature_c": 45},
                                },
                            },
                            "id": "call-render",
                        }
                    ],
                ),
                AIMessage(content="已生成实验方案，请审阅。"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={
                "list_templates": TemplateListInvoker(),
                "render_experiment_plan": TemplateRenderInvoker(card),
            },
            checkpointer=InMemorySaver(),
            skills=SkillRegistry.default(),
            catalog=ToolCatalog.default(),
            events=writer,
        ).compile()
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            stage="material",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "编写实验方案"}]
            ),
            request_id="req-material",
            active_skills=MATERIAL_SKILLS,
        )

        await RunOrchestrator(graph, writer).run(request, "run-material")

        decisions = [e for e in writer.events if e[1] == SSEEventType.REVIEW_DECIDED]
        assert [d[2]["decision"] for d in decisions] == ["allow", "allow"]
        assert {d[2]["mcp_server"] for d in decisions} == {"templates"}
        created = [e for e in writer.events if e[1] == SSEEventType.ARTIFACT_CREATED]
        assert len(created) == 1
        data = created[0][2]
        assert data["artifact_type"] == "experiment_plan"
        assert data["title"] == "实验方案：高镍三元电解液候选配方 A"
        assert data["refs"] == [data["artifact_id"]]
        payload = ExperimentPlanPayload.model_validate(data["payload"])
        assert [section.title for section in payload.sections][0] == "实验目的"
        assert len(payload.steps) == 5
        assert payload.bill_of_materials[0].name == "碳酸乙烯酯"
        assert payload.bill_of_materials[0].amount == 30.0

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["artifacts"] == [data["artifact_id"]]

    async def test_formulation_to_material_handoff_initializes_session_and_exports_plan(
        self,
    ) -> None:
        secret = "test-internal-jwt-secret-for-material-handoff"
        server = uvicorn.Server(
            uvicorn.Config(
                TemplateApplication(
                    TemplateSettings(
                        database_url="postgresql://unused",
                        internal_jwt_secret=secret,
                        required_scope="mcp:templates",
                    ),
                    repository=FakeTemplateRepository(),
                ).app,
                host="127.0.0.1",
                port=0,
                log_level="warning",
                lifespan="on",
            )
        )
        task = asyncio.create_task(server.serve())
        try:
            for _ in range(500):
                if server.started:
                    break
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            client = McpToolClient(
                McpServerConfig(
                    name="templates",
                    url=f"http://127.0.0.1:{port}/mcp",
                    scope="mcp:templates",
                    timeout_seconds=10.0,
                    max_retries=0,
                ),
                secret,
            )
            model = ScriptedToolModel(turns=DemoScript.material_turns())
            writer = FakeEventWriter()
            graph = ReActGraph(
                model,
                tools={
                    "list_templates": McpTool(client, "list_templates"),
                    "render_experiment_plan": McpTool(client, "render_experiment_plan"),
                },
                checkpointer=InMemorySaver(),
                skills=SkillRegistry.default(),
                catalog=ToolCatalog.default(),
                events=writer,
            ).compile()
            orchestrator = RunOrchestrator(graph, writer, skills=SkillRegistry.default())
            consumer = HandoffConsumer(RuntimeHandoffInitializer(graph, orchestrator), writer)
            session_id = uuid4()
            event = HandoffConfirmedEvent(
                handoff_id=str(uuid4()),
                from_session_id=str(uuid4()),
                to_session_id=str(session_id),
                tenant_id=str(TENANT_ID),
                user_id=str(uuid4()),
                stage="material",
                instruction="优先验证成膜性能",
                prompt="基于上游候选配方编写实验方案与物料清单。",
                payload={
                    "formulation": {
                        "components": COMPONENTS,
                        "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                    },
                    "validation_report": {"passed": True, "rules_checked": 10},
                    "evidence_refs": ["P-1"],
                },
                artifact_refs=["art-upstream-formulation"],
                suggested_skills=MATERIAL_SKILLS,
                review_mode="auto",
                request_id="req-handoff-material",
            )

            assert await consumer.handle_event("evt-material", event.model_dump_json()) is True
        finally:
            server.should_exit = True
            await task

        config = {"configurable": {"thread_id": str(session_id)}}
        snapshot = await graph.aget_state(config)
        values = snapshot.values
        assert values["stage"] == "material"
        assert values["active_skills"] == MATERIAL_SKILLS
        handoff_payload = values["handoff_context"]["payload"]
        assert handoff_payload["formulation"]["components"][0]["name"] == "碳酸乙烯酯"
        assert handoff_payload["validation_report"]["passed"] is True
        assert values["messages"][0].content == event.prompt

        created = [e for e in writer.events if e[1] == SSEEventType.ARTIFACT_CREATED]
        assert len(created) == 1
        data = created[0][2]
        assert data["artifact_type"] == "experiment_plan"
        plan = ExperimentPlanPayload.model_validate(data["payload"])
        assert plan.template_id == "electrolyte_preparation"
        assert plan.template_version == 2
        assert plan.title == "实验方案：高镍三元电解液候选配方 A"
        assert len(plan.sections) == 5
        assert len(plan.steps) == 5
        assert len(plan.bill_of_materials) == 4
        assert plan.bill_of_materials[3].name == "六氟磷酸锂"
        assert plan.bill_of_materials[3].amount == 20.0

        completed = [e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED]
        assert [c[2]["tool_name"] for c in completed] == [
            "list_templates",
            "render_experiment_plan",
        ]
        assert all(c[2]["status"] == "success" for c in completed)
        assert (
            completed[0][2]["output"]["items"][0]["template_id"]
            == "electrode_slurry_preparation"
        )
        assert SSEEventType.MESSAGE_COMPLETED in [e[1] for e in writer.events]

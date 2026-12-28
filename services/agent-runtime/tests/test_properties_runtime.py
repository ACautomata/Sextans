from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import uvicorn
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from properties.config import Settings as PropertiesSettings
from properties.main import PropertiesApplication
from runtime.app.config import Settings
from runtime.app.demo import DemoScript
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.review.classifier import LlmReviewClassifier, ScriptedReviewClassifier
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)


class RecordingEventWriter:
    """Event writer double that collects emitted runtime events."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class TestPropertiesRuntime:
    def test_agent_runtime_application_builds_properties_mcp_registry_from_settings(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("MCP_COMPOUND_URL", "http://compound-library:8002/mcp")
        monkeypatch.setenv("MCP_PROPERTIES_URL", "http://molecule-properties:8003/mcp")
        application = RuntimeApplication()
        registry = application.build_mcp_registry(ToolCatalog.default())
        assert "compound" in registry.server_names
        assert "properties" in registry.server_names
        properties_client = registry._clients["properties"]  # noqa: SLF001
        assert properties_client.config.scope == "mcp:properties"
        assert properties_client.config.timeout_seconds == 30.0

    def test_agent_runtime_application_can_disable_properties_mcp(self, monkeypatch) -> None:
        monkeypatch.setenv("MCP_COMPOUND_URL", "http://compound-library:8002/mcp")
        monkeypatch.setenv("MCP_PROPERTIES_URL", "")
        monkeypatch.setenv("MCP_KNOWLEDGE_URL", "")
        monkeypatch.setenv("MCP_FORMULATION_URL", "")
        monkeypatch.setenv("MCP_TEMPLATES_URL", "")
        monkeypatch.setenv("MCP_MEMORY_URL", "")
        monkeypatch.setenv("MCP_COLLABORATION_URL", "")
        monkeypatch.setenv("MCP_NUMERICS_URL", "")
        monkeypatch.setenv("MCP_PLANNING_URL", "")
        application = RuntimeApplication()
        registry = application.build_mcp_registry(ToolCatalog.default())
        assert registry.server_names == ("compound",)

    def test_properties_tool_catalog_exposes_opt_in_conformer_coordinates(self) -> None:
        schema = ToolCatalog.default().schema_for("compute_properties")
        assert schema is not None
        conformer = schema["properties"]["include_conformer"]
        assert conformer["type"] == "boolean"
        assert conformer["default"] is False
        assert "include_conformer" not in schema.get("required", [])

    def test_settings_read_properties_and_skills_configuration(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "scripted",
                "MCP_PROPERTIES_URL": "http://molecule-properties:8003/mcp",
                "MCP_PROPERTIES_SCOPE": "mcp:properties",
                "MCP_PROPERTIES_TIMEOUT_SECONDS": "25",
                "SKILLS_DIR": "/etc/sextans/skills",
            }
        )
        assert settings.mcp_properties_url == "http://molecule-properties:8003/mcp"
        assert settings.mcp_properties_scope == "mcp:properties"
        assert settings.mcp_properties_timeout_seconds == 25.0
        assert settings.skills_dir == "/etc/sextans/skills"

    def test_molecule_demo_script_validates_before_confirmed_publication(self) -> None:
        turns = DemoScript.molecule_turns()
        call = turns[0].tool_calls[0]
        assert call["name"] == "rank_candidates"
        assert turns[1].tool_calls[0]["name"] == "publish_ranked_candidates"
        assert turns[1].tool_calls[0]["args"] == call["args"]
        assert len(call["args"]["candidates"]) >= 2
        assert "homo_ev" in call["args"]["criteria"]["weights"]
        assert turns[-1].content

    async def test_graph_rank_candidates_through_real_properties_mcp_emits_artifact(self) -> None:

        secret = "test-internal-jwt-secret-for-properties-e2e"
        server = uvicorn.Server(
            uvicorn.Config(
                PropertiesApplication(
                    PropertiesSettings(internal_jwt_secret=secret, required_scope="mcp:properties")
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
                    name="properties",
                    url=f"http://127.0.0.1:{port}/mcp",
                    scope="mcp:properties",
                    timeout_seconds=10.0,
                    max_retries=0,
                ),
                secret,
            )
            model = ScriptedToolModel(
                turns=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "publish_ranked_candidates",
                                "args": {
                                    "candidates": [
                                        {
                                            "molecule_id": "M-001",
                                            "name": "1,3-丙烷磺酸内酯",
                                            "smiles": "O=S1(=O)CCCO1",
                                        },
                                        {
                                            "molecule_id": "M-002",
                                            "name": "碳酸乙烯酯",
                                            "smiles": "C1COC(=O)O1",
                                        },
                                    ],
                                    "criteria": {
                                        "weights": {"homo_ev": -1.0, "logp": -0.5},
                                        "top_k": 2,
                                    },
                                },
                                "id": "call-rank",
                            }
                        ],
                    ),
                    AIMessage(content="已整理候选分子产物"),
                ]
            )
            writer = RecordingEventWriter()
            graph = ReActGraph(
                model,
                tools={"publish_ranked_candidates": McpTool(client, "publish_ranked_candidates")},
                checkpointer=InMemorySaver(),
                events=writer,
            ).compile()
            request = RuntimeRunRequest(
                session_id=uuid4(),
                tenant_id=uuid4(),
                user_id=uuid4(),
                stage="molecule",
                message=RuntimeMessage(
                    id=uuid4(), seq=1, content=[{"type": "text", "text": "筛选成膜添加剂"}]
                ),
                request_id="req-e2e",
                active_skills=["molecule_screening"],
            )
            orchestrator = RunOrchestrator(graph, writer)
            await orchestrator.run(request, "run-e2e")
            assert not [
                event for event in writer.events if event[1] == SSEEventType.ARTIFACT_CREATED
            ]
            interrupt = next(
                event[2] for event in writer.events if event[1] == SSEEventType.INTERRUPT_REQUESTED
            )
            await orchestrator.resume(
                RuntimeResumeRequest(
                    session_id=request.session_id,
                    tenant_id=request.tenant_id,
                    user_id=request.user_id,
                    interrupt_id=interrupt["interrupt_id"],
                    idempotency_key="confirm-molecule-publication",
                    response=InterruptResponse(action=InterruptAction.CONFIRM),
                    request_id="req-confirm-molecule-publication",
                ),
                "run-e2e-confirmed",
            )
        finally:
            server.should_exit = True
            await task

        created = [event for event in writer.events if event[1] == SSEEventType.ARTIFACT_CREATED]
        assert len(created) == 1
        data = created[0][2]
        assert data["artifact_type"] == "molecule_candidates"
        assert data["refs"] == []
        assert len(data["payload"]["candidates"]) == 2
        assert data["validation"]["artifact_id"] == data["artifact_id"]
        assert data["payload"]["candidates"][0]["rationale"]
        completed = next(
            event for event in writer.events if event[1] == SSEEventType.TOOL_CALL_COMPLETED
        )
        assert completed[2]["status"] == "success"

    def test_knowledge_mcp_timeout_default_covers_fallback_budget(self, monkeypatch) -> None:
        monkeypatch.setenv("MCP_KNOWLEDGE_URL", "http://knowledge:8004/mcp")
        application = RuntimeApplication()
        registry = application.build_mcp_registry(ToolCatalog.default())
        knowledge = registry._clients["knowledge"]  # noqa: SLF001
        assert knowledge.config.timeout_seconds == 35.0
        assert knowledge.config.call_budget_seconds == 40.0
        assert knowledge.call_budget_seconds == 41.0
        assert knowledge.call_budget_seconds > knowledge.config.timeout_seconds

        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "scripted",
                "MCP_KNOWLEDGE_TIMEOUT_SECONDS": "22",
            }
        )
        assert settings.mcp_knowledge_timeout_seconds == 22.0

    def test_demo_tools_are_registered_only_for_explicit_review_demo_script(self) -> None:

        assert DemoScript.tools_for("") == {}
        assert DemoScript.tools_for("molecule_demo") == {}
        assert DemoScript.tools_for("review_demo") == {
            "compute_properties": DemoScript.compute_properties
        }

    async def test_unavailable_properties_service_reports_unavailable_instead_of_fabricating(
        self,
    ) -> None:

        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "compute_properties",
                            "args": {"smiles": ["CCO"], "properties": ["mw"]},
                            "id": "call-props",
                        }
                    ],
                ),
                AIMessage(content="物性服务暂不可用，已告知用户。"),
            ]
        )
        writer = RecordingEventWriter()
        graph = ReActGraph(
            model,
            tools=DemoScript.tools_for("molecule_demo"),
            checkpointer=InMemorySaver(),
            events=writer,
        ).compile()
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "计算物性"}]
            ),
            request_id="req-props",
            active_skills=["molecule_screening"],
        )
        await RunOrchestrator(graph, writer).run(request, "run-props")

        completed = next(
            data for _sid, kind, data in writer.events if kind == SSEEventType.TOOL_CALL_COMPLETED
        )
        assert completed["status"] == "error"
        assert completed["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert completed["error"]["message"] == "该服务暂不可用"
        assert completed["output"]["ok"] is False
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(m for m in snapshot.values["messages"] if m.type == "tool")
        payload = json.loads(tool_message.content)
        assert payload["ok"] is False
        assert payload["error"]["message"] == "该服务暂不可用"
        assert "results" not in payload

    def test_review_classifier_uses_auto_review_model_purpose(self) -> None:

        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "scripted",
                "AGENT_MAIN_MODEL": "main-model",
                "AUTO_REVIEW_MODEL": "review-model",
            }
        )
        application = RuntimeApplication(settings)
        llm, classifier = application._build_llm_and_classifier()  # noqa: SLF001
        assert llm.model_name == "main-model"
        assert isinstance(classifier, LlmReviewClassifier)
        assert classifier._llm.model_name == "review-model"  # noqa: SLF001

        demo = RuntimeApplication(
            Settings.from_env({"INTERNAL_JWT_SECRET": "secret", "FAKE_LLM_SCRIPT": "molecule_demo"})
        )
        _demo_llm, demo_classifier = demo._build_llm_and_classifier()  # noqa: SLF001
        assert isinstance(demo_classifier, ScriptedReviewClassifier)

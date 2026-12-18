from __future__ import annotations

from runtime_app.config import Settings
from runtime_app.main import RuntimeApplication
from runtime_app.skills.catalog import ToolCatalog


def test_runtime_application_builds_properties_mcp_registry_from_settings(monkeypatch) -> None:
    monkeypatch.setenv("MCP_COMPOUND_URL", "http://compound-library:8002/mcp")
    monkeypatch.setenv("MCP_PROPERTIES_URL", "http://molecule-properties:8003/mcp")
    application = RuntimeApplication()
    registry = application.build_mcp_registry(ToolCatalog.default())
    assert "compound" in registry.server_names
    assert "properties" in registry.server_names
    properties_client = registry._clients["properties"]  # noqa: SLF001
    assert properties_client.config.scope == "mcp:properties"
    assert properties_client.config.timeout_seconds == 30.0


def test_runtime_application_can_disable_properties_mcp(monkeypatch) -> None:
    monkeypatch.setenv("MCP_COMPOUND_URL", "http://compound-library:8002/mcp")
    monkeypatch.setenv("MCP_PROPERTIES_URL", "")
    monkeypatch.setenv("MCP_KNOWLEDGE_URL", "")
    monkeypatch.setenv("MCP_FORMULATION_URL", "")
    monkeypatch.setenv("MCP_TEMPLATES_URL", "")
    application = RuntimeApplication()
    registry = application.build_mcp_registry(ToolCatalog.default())
    assert registry.server_names == ("compound",)


def test_settings_read_properties_and_skills_configuration() -> None:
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


def test_molecule_demo_script_calls_rank_candidates() -> None:
    turns = RuntimeApplication.molecule_demo_turns()
    call = turns[0].tool_calls[0]
    assert call["name"] == "rank_candidates"
    assert len(call["args"]["candidates"]) >= 2
    assert "homo_ev" in call["args"]["criteria"]["weights"]
    assert turns[-1].content


async def test_graph_rank_candidates_through_real_properties_mcp_emits_artifact() -> None:
    import asyncio
    from typing import Any
    from uuid import uuid4

    import uvicorn
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from properties.config import Settings as PropertiesSettings
    from properties.main import PropertiesApplication
    from runtime_app.graph import ReActGraph
    from runtime_app.llm import ScriptedToolModel
    from runtime_app.mcp.client import McpServerConfig, McpTool, McpToolClient
    from runtime_app.runner import RunOrchestrator
    from sextans_contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType

    class EventWriter:
        def __init__(self) -> None:
            self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

        async def emit(self, session_id, event_type, data) -> str:
            self.events.append((str(session_id), event_type, data))
            return str(len(self.events))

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
                            "name": "rank_candidates",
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
        writer = EventWriter()
        graph = ReActGraph(
            model,
            tools={"rank_candidates": McpTool(client, "rank_candidates")},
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
        await RunOrchestrator(graph, writer).run(request, "run-e2e")
    finally:
        server.should_exit = True
        await task

    created = [event for event in writer.events if event[1] == SSEEventType.ARTIFACT_CREATED]
    assert len(created) == 1
    data = created[0][2]
    assert data["artifact_type"] == "molecule_candidates"
    assert data["refs"] == [data["artifact_id"]]
    assert len(data["payload"]["candidates"]) == 2
    assert data["payload"]["candidates"][0]["rationale"]
    completed = next(
        event for event in writer.events if event[1] == SSEEventType.TOOL_CALL_COMPLETED
    )
    assert completed[2]["status"] == "success"

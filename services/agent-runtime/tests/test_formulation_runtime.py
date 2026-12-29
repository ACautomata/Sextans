from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import uvicorn
from domain_validation_support import DomainValidationTestReport
from formulation.application.formulation.publication import PublicationConflict
from formulation.application.formulation.seed import SeedDataLoader
from formulation.config import Settings as FormulationSettings
from formulation.main import FormulationApplication
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import PrivateAttr
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.demo import DemoScript
from runtime.app.graph import ReActGraph
from runtime.app.handoff.consumer import HandoffConsumer, RuntimeHandoffInitializer
from runtime.app.handoff.draft import HandoffDraftGraph, HandoffDraftRunner
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    HandoffConfirmedEvent,
    InterruptAction,
    InterruptResponse,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)

SEED_DIR = (
    Path(__file__).resolve().parents[2]
    / "mcp"
    / "formulation-rules"
    / "src"
    / "formulation"
    / "seed"
)
TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
FORMULATION_SKILLS = ["formulation_screening", "formulation_rules", "literature_search"]

VALID_COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
]


class PublishFormulationInvoker:
    def __init__(self, artifact_card: dict[str, Any]) -> None:
        self.artifact_card = artifact_card

    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": "1",
            "operation_id": "test-publication",
            "validation": self.artifact_card["validation"],
            "artifact_card": self.artifact_card,
            "summary": "已核验并发布；仅通过当前编码规则",
        }


class SimilarFormulationInvoker:
    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": "1",
            "spec": args["spec"],
            "items": [
                {
                    "formulation_id": "f-1",
                    "name": "高镍三元电解液基准配方",
                    "components": VALID_COMPONENTS,
                    "process_params": {"temperature_c": 45},
                    "source": "seed",
                    "similarity": 0.95,
                    "match_reason": "共享 4 个组分",
                }
            ],
            "total": 1,
            "summary": "找到 1 个相似配方",
        }


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class FakeFormulationRepository:
    """In-memory formulation repository seeded from the bundled seed files."""

    def __init__(self, tenant_id: UUID = TENANT_ID) -> None:
        self.rules = SeedDataLoader.load_rules(SEED_DIR / "rules.json", tenant_id)
        self.formulations = SeedDataLoader.load_formulations(
            SEED_DIR / "formulations.json", tenant_id
        )

    async def list_active_rules(self, tenant_id: UUID):
        return [rule for rule in self.rules if rule.tenant_id == tenant_id and rule.active]

    async def list_formulations(self, tenant_id: UUID):
        return [item for item in self.formulations if item.tenant_id == tenant_id]

    async def upsert_rules(self, tenant_id, rules) -> int:
        return len(rules)

    async def upsert_formulations(self, tenant_id, formulations) -> int:
        return len(formulations)

    async def publish(self, tenant_id, publication):
        if not hasattr(self, "publications"):
            self.publications = {}
        existing = self.publications.get((tenant_id, publication.operation_id))
        if existing is not None:
            if existing.report.input_hash != publication.report.input_hash:
                raise PublicationConflict("operation_id 已用于另一份配方输入")
            return existing
        self.publications[(tenant_id, publication.operation_id)] = publication
        return publication

    async def get_publication(self, tenant_id, operation_id):
        return getattr(self, "publications", {}).get((tenant_id, operation_id))

    async def get_validation(self, tenant_id, validation_id):
        return next(
            (
                item
                for (tenant, _), item in getattr(self, "publications", {}).items()
                if tenant == tenant_id and item.report.validation_id == str(validation_id)
            ),
            None,
        )

    async def count_publications(self, tenant_id):
        return sum(
            1
            for (tenant, _), item in getattr(self, "publications", {}).items()
            if tenant == tenant_id and item.report.passed
        )

    async def ping(self) -> bool:
        return True


class FakeKnowledgeInvoker:
    async def invoke(self, args: dict[str, Any], context) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": "1",
            "query": args.get("query", ""),
            "passages": [
                {
                    "passage_id": "p-fec-1",
                    "corpus_id": "c-1",
                    "source_type": "literature",
                    "title": "高镍三元正极电解液成膜添加剂研究进展",
                    "authors_or_assignee": "张伟, 李娜",
                    "year": 2023,
                    "identifier": "10.1000/sextans.2023.001",
                    "locator": {"page": 3, "section": "2 成膜添加剂作用机理"},
                    "excerpt": "氟代碳酸乙烯酯（FEC）可在高镍正极表面形成稳定的界面膜。",
                    "score": 0.82,
                }
            ],
            "total": 1,
            "fallback": None,
            "low_confidence": False,
            "summary": "检索「成膜添加剂」共命中 1 条文献依据",
        }












DRAFT_WITHOUT_SKILLS = json.dumps(
    {
        "prompt": "基于上游候选分子筛选满足高镍三元电解液要求的配方。",
        "payload": {
            "candidates": [
                {
                    "molecule_id": "M-001",
                    "smiles": "O=S1(=O)CCCO1",
                    "name": "1,3-丙烷磺酸内酯",
                    "properties": {"homo_ev": -7.1},
                    "rank": 1,
                    "rationale": "成膜性能好",
                }
            ],
            "criteria": {"weights": {"homo_ev": -1.0}},
            "evidence_refs": [],
        },
        "artifact_refs": [],
        "suggested_skills": [],
        "redaction_notes": [],
    },
    ensure_ascii=False,
)


class DraftModel(BaseChatModel):
    """Chat model whose handoff draft deliberately omits suggested skills."""

    _scripted: ScriptedChatModel = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        self._scripted = ScriptedChatModel(responder=self._reply)

    def _reply(self, messages: list[BaseMessage]) -> str:
        if any(
            isinstance(message, SystemMessage) and "交接文档草稿" in str(message.content)
            for message in messages
        ):
            return DRAFT_WITHOUT_SKILLS
        return "已收到你的消息"

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._scripted._generate(messages)

    async def _astream(self, messages, *args, **kwargs):
        async for chunk in self._scripted._astream(messages, *args, **kwargs):
            yield chunk


class TestFormulationRuntime:
    def tool_call(self, name: str, args: dict[str, Any], call_id: str) -> AIMessage:
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])

    def test_settings_and_registry_include_formulation_mcp_and_stage_capabilities(self, 
        monkeypatch,
    ) -> None:
        monkeypatch.setenv("MCP_FORMULATION_URL", "http://formulation-rules:8005/mcp")
        monkeypatch.setenv("MCP_FORMULATION_SCOPE", "mcp:formulation")
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "scripted",
                "MCP_FORMULATION_URL": "http://formulation-rules:8005/mcp",
                "MCP_FORMULATION_SCOPE": "mcp:formulation",
            }
        )
        assert settings.mcp_formulation_url == "http://formulation-rules:8005/mcp"
        assert settings.mcp_formulation_scope == "mcp:formulation"

        application = RuntimeApplication()
        registry = application.build_mcp_registry(ToolCatalog.default())
        assert "formulation" in registry.server_names
        formulation_client = registry._clients["formulation"]  # noqa: SLF001
        assert formulation_client.config.scope == "mcp:formulation"

        skills = SkillRegistry.default()
        skills.validate_bound_tools(ToolCatalog.default())
        assert skills.default_for_stage("formulation") == tuple(FORMULATION_SKILLS)
        rules_skill = skills.get("formulation_rules")
        assert rules_skill is not None
        assert rules_skill.name == "配方规则校验"
        assert set(rules_skill.bound_tools) == {
            "validate_formulation",
            "validate_and_publish_formulation",
            "find_similar_formulations",
        }
        tools = skills.tools_for(FORMULATION_SKILLS)
        assert {
            "validate_formulation",
            "find_similar_formulations",
            "list_corpora",
            "search_knowledge",
            "fetch_passage",
        } <= tools

    def test_formulation_demo_script_calls_validate_similar_and_knowledge(self) -> None:
        turns = DemoScript.formulation_turns()
        names = [call["name"] for turn in turns if turn.tool_calls for call in turn.tool_calls]
        assert names == [
            "validate_formulation",
            "validate_and_publish_formulation",
            "find_similar_formulations",
            "search_knowledge",
        ]
        validate_args = turns[0].tool_calls[0]["args"]
        assert len(validate_args["components"]) >= 3
        assert validate_args["process_params"]["water_content_ppm"] <= 20
        assert turns[-1].content

    async def test_formulation_stage_graph_validates_and_publishes_candidates_artifact(
        self,
    ) -> None:
        card = {
            "schema_version": "1",
            "artifact_type": "formulation_candidates",
            "title": "候选配方：高镍三元电解液候选配方 A",
            "summary": "高镍三元电解液候选配方 A 通过 10 条规则校验",
            "payload": {
                "candidates": [
                    {
                        "name": "高镍三元电解液候选配方 A",
                        "components": VALID_COMPONENTS,
                        "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                        "validation_report": {"passed": True, "rules_checked": 10},
                    }
                ]
            },
            "refs": [],
        }

        card = DomainValidationTestReport.bind(
            card, "0190f000-0000-7000-8000-0000000000d2", "formulation_candidates"
        )

        model = ScriptedToolModel(
            turns=[
                self.tool_call(
                    "validate_and_publish_formulation",
                    {
                        "components": VALID_COMPONENTS,
                        "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                        "name": "高镍三元电解液候选配方 A",
                    },
                    "call-validate",
                ),
                self.tool_call(
                    "find_similar_formulations",
                    {"spec": {"components": VALID_COMPONENTS}},
                    "call-similar",
                ),
                self.tool_call(
                    "search_knowledge", {"query": "FEC 成膜添加剂", "top_k": 5}, "call-kb"
                ),
                AIMessage(content="已校验候选配方并整理规则校验报告与文献依据。"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={
                "validate_and_publish_formulation": PublishFormulationInvoker(card),
                "find_similar_formulations": SimilarFormulationInvoker(),
                "search_knowledge": FakeKnowledgeInvoker(),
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
            stage="formulation",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "筛选高镍三元电解液配方"}]
            ),
            request_id="req-formulation",
            active_skills=FORMULATION_SKILLS,
        )

        orchestrator = RunOrchestrator(graph, writer)
        await orchestrator.run(request, "run-formulation")
        assert not [e for e in writer.events if e[1] == SSEEventType.ARTIFACT_CREATED]
        interrupt = next(
            e[2] for e in writer.events if e[1] == SSEEventType.INTERRUPT_REQUESTED
        )
        await orchestrator.resume(
            RuntimeResumeRequest(
                session_id=request.session_id,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                interrupt_id=interrupt["interrupt_id"],
                idempotency_key="confirm-formulation-publication",
                response=InterruptResponse(action=InterruptAction.CONFIRM),
                request_id="req-confirm-formulation-publication",
            ),
            "run-formulation-confirmed",
        )

        decisions = [e for e in writer.events if e[1] == SSEEventType.REVIEW_DECIDED]
        assert [d[2]["decision"] for d in decisions] == ["escalate", "allow", "allow"]
        assert {d[2]["mcp_server"] for d in decisions} == {"formulation", "knowledge"}
        completed = [e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED]
        assert [c[2]["status"] for c in completed] == ["success", "success", "success"]
        knowledge_output = completed[2][2]["output"]
        assert knowledge_output["passages"][0]["locator"]["page"] == 3

        created = [e for e in writer.events if e[1] == SSEEventType.ARTIFACT_CREATED]
        assert len(created) == 1
        data = created[0][2]
        assert data["artifact_type"] == "formulation_candidates"
        assert data["title"] == "候选配方：高镍三元电解液候选配方 A"
        assert data["refs"] == []
        candidate = data["payload"]["candidates"][0]
        assert candidate["components"][0]["ratio"] == 0.3
        assert candidate["process_params"]["water_content_ppm"] == 12
        assert candidate["validation_report"]["passed"] is True

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert snapshot.values["artifacts"] == [data["artifact_id"]]

    async def test_formulation_handoff_initializes_session_and_produces_candidates(self) -> None:
        secret = "test-internal-jwt-secret-for-formulation-handoff"
        server = uvicorn.Server(
            uvicorn.Config(
                FormulationApplication(
                    FormulationSettings(
                        database_url="postgresql://unused",
                        internal_jwt_secret=secret,
                        required_scope="mcp:formulation",
                    ),
                    repository=FakeFormulationRepository(),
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
                    name="formulation",
                    url=f"http://127.0.0.1:{port}/mcp",
                    scope="mcp:formulation",
                    timeout_seconds=10.0,
                    max_retries=0,
                ),
                secret,
            )
            model = ScriptedToolModel(turns=DemoScript.formulation_turns())
            writer = FakeEventWriter()
            graph = ReActGraph(
                model,
                tools={
                    "validate_formulation": McpTool(client, "validate_formulation"),
                    "validate_and_publish_formulation": McpTool(
                        client, "validate_and_publish_formulation"
                    ),
                    "find_similar_formulations": McpTool(client, "find_similar_formulations"),
                    "search_knowledge": FakeKnowledgeInvoker(),
                },
                checkpointer=InMemorySaver(),
                skills=SkillRegistry.default(),
                catalog=ToolCatalog.default(),
                context_budget=ContextBudget(max_tokens=32000),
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
                stage="formulation",
                instruction="优先考虑成膜性能与成本",
                prompt="基于上游候选分子筛选满足高镍三元电解液要求的配方。",
                payload={
                    "candidates": [
                        {
                            "molecule_id": "M-001",
                            "smiles": "O=S1(=O)CCCO1",
                            "name": "1,3-丙烷磺酸内酯",
                            "properties": {"homo_ev": -7.1},
                            "rank": 1,
                            "rationale": "成膜性能好",
                        }
                    ],
                    "criteria": {"weights": {"homo_ev": -1.0}},
                    "evidence_refs": ["P-1"],
                },
                artifact_refs=["art-upstream-1"],
                suggested_skills=FORMULATION_SKILLS,
                review_mode="auto",
                request_id="req-handoff-formulation",
            )

            assert await consumer.handle_event("evt-formulation", event.model_dump_json()) is True
            assert not [e for e in writer.events if e[1] == SSEEventType.ARTIFACT_CREATED]
            interrupt = next(
                e[2] for e in writer.events if e[1] == SSEEventType.INTERRUPT_REQUESTED
            )
            await orchestrator.resume(
                RuntimeResumeRequest(
                    session_id=session_id,
                    tenant_id=event.tenant_id,
                    user_id=event.user_id,
                    interrupt_id=interrupt["interrupt_id"],
                    idempotency_key="handoff-confirm-formulation-publication",
                    response=InterruptResponse(action=InterruptAction.CONFIRM),
                    request_id="req-handoff-confirm-formulation-publication",
                ),
                "run-handoff-formulation-confirmed",
            )
        finally:
            server.should_exit = True
            await task

        config = {"configurable": {"thread_id": str(session_id)}}
        snapshot = await graph.aget_state(config)
        values = snapshot.values
        assert values["stage"] == "formulation"
        assert values["active_skills"] == FORMULATION_SKILLS
        assert values["handoff_context"]["payload"]["candidates"][0]["molecule_id"] == "M-001"
        assert values["handoff_init_status"] == "completed"
        assert values["messages"][0].content == event.prompt

        created = [e for e in writer.events if e[1] == SSEEventType.ARTIFACT_CREATED]
        assert len(created) == 1
        data = created[0][2]
        assert data["artifact_type"] == "formulation_candidates"
        assert data["payload"]["candidates"][0]["name"] == "高镍三元电解液候选配方 A"
        assert data["payload"]["candidates"][0]["validation_report"]["passed"] is True
        assert data["payload"]["candidates"][0]["components"][0]["name"] == "碳酸乙烯酯"
        assert data["payload"]["candidates"][0]["process_params"]["water_content_ppm"] == 12

        completed = [e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED]
        assert [c[2]["tool_name"] for c in completed] == [
            "validate_formulation",
            "validate_and_publish_formulation",
            "find_similar_formulations",
            "search_knowledge",
        ]
        assert all(c[2]["status"] == "success" for c in completed)
        assert completed[2][2]["output"]["items"][0]["name"] == "高镍三元电解液基准配方"
        assert completed[3][2]["output"]["passages"][0]["title"]
        assert SSEEventType.MESSAGE_COMPLETED in [e[1] for e in writer.events]

        event_count = len(writer.events)
        completed_before = len(completed)
        messages_before = len(
            [e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED]
        )
        assert await consumer.handle_event("evt-formulation-dup", event.model_dump_json()) is False
        # The declined duplicate emits only a terminal idle status; no turn reruns.
        after = writer.events[event_count:]
        assert [kind for _sid, kind, _data in after] == [SSEEventType.SESSION_STATUS]
        assert after[0][2]["status"] == "idle"
        assert after[0][2]["run_id"]
        assert len([e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED]) == (
            completed_before
        )
        assert len([e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED]) == (
            messages_before
        )

    async def test_handoff_draft_falls_back_to_formulation_stage_capabilities(self) -> None:
        model = DraftModel()
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        orchestrator = RunOrchestrator(graph, FakeEventWriter())
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=TENANT_ID,
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "找成膜添加剂"}]
            ),
            request_id="req-draft",
            active_skills=["molecule_screening"],
        )
        await orchestrator.run(request, "run-draft")
        runner = HandoffDraftRunner(
            graph, HandoffDraftGraph(model).compile(), SkillRegistry.default()
        )
        draft = await runner.draft(request.session_id, "")
        assert draft.to_stage == "formulation"
        assert draft.suggested_skills == FORMULATION_SKILLS

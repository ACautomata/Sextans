from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

from memory.application.archive.model import (
    ActorRecordFilter,
    ArchiveRecordCandidate,
    ArchiveResultProjector,
    ArchiveScopePolicy,
)
from memory.application.archive.use_case import SessionArchiveRetrieval
from memory.application.hotnote.model import TaskAccess
from memory.application.index.access import MemoryAuthorization
from memory.config import Settings
from memory.server import MemoryMcpServer
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.rules import ArgumentSchemaRule, CapabilityWhitelistRule
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from runtime.app.tools import ToolContext
from sextans.common.search import CjkBigramTokenizer
from test_memory_public_mcp import SECRET, LiveMemoryServer

ARCHIVE_TOOLS = (
    "memory_archive_search",
    "memory_archive_read",
    "memory_archive_window",
)


class InMemoryArchiveStore:
    def __init__(self, tenant_id: UUID, session_id: UUID, owner_id: UUID) -> None:
        self.rows = [
            ArchiveRecordCandidate(
                record_id=uuid4(),
                tenant_id=tenant_id,
                user_id=owner_id,
                session_id=session_id,
                sequence=1,
                kind="tool.result",
                actor_kind="main_assistant",
                actor_id="main",
                role="member",
                content="原始记录低温电解液参数",
                sha256=hashlib.sha256(
                    "原始记录低温电解液参数".encode()
                ).hexdigest(),
            )
        ]

    async def search(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        query: str,
        row_limit: int,
    ) -> list[ArchiveRecordCandidate]:
        return [
            row
            for row in self.rows
            if row.session_id == session_id
            and row.tenant_id == tenant_id
            and row.kind != "model.request"
        ][: row_limit + 1]

    async def read(
        self, *, tenant_id: UUID, record_id: UUID
    ) -> ArchiveRecordCandidate | None:
        return next(
            (row for row in self.rows if row.record_id == record_id), None
        )

    async def window(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        start_sequence: int,
        end_sequence: int | None,
        row_limit: int,
    ) -> list[ArchiveRecordCandidate]:
        return [row for row in self.rows if row.sequence >= start_sequence]


class InMemoryAccess:
    def __init__(self, tenant_id: UUID, session_id: UUID, owner_id: UUID) -> None:
        self._task = TaskAccess(
            tenant_id=tenant_id,
            session_id=session_id,
            owner_id=owner_id,
            can_read=True,
            can_write=True,
            writable=True,
        )

    async def authorize(self, identity, session_id, *, write):
        return self._task if session_id == self._task.session_id else None


class TestArchiveSearchToolsRuntime:
    def test_catalog_whitelist_schema_and_prompt_expose_archive_tools(self) -> None:
        catalog = ToolCatalog.default()
        skills = SkillRegistry.default()
        whitelist = CapabilityWhitelistRule(skills)
        schema_rule = ArgumentSchemaRule(catalog)
        context = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            active_skills=(),
            actor_kind="main_assistant",
        )
        for name in ARCHIVE_TOOLS:
            definition = catalog.get(name)
            assert definition is not None and definition.mcp_server == "memory"
            assert definition.args_schema.get("additionalProperties") is False
            assert (
                whitelist.check(ReviewRequest("c1", name, {}), context) is None
            )
        assert schema_rule.check(
            ReviewRequest(
                "c2",
                "memory_archive_search",
                {"session_id": str(uuid4()), "query": "低温"},
            ),
            context,
        ) is None
        assert schema_rule.check(
            ReviewRequest(
                "c3",
                "memory_archive_search",
                {"session_id": str(uuid4()), "query": "低温", "row_limit": 0},
            ),
            context,
        ) is not None

        teammate_context = ReviewContext(
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=context.session_id,
            active_skills=(),
            allowed_tools=("memory_archive_search",),
            actor_kind="teammate",
        )
        assert whitelist.check(
            ReviewRequest("c4", "memory_archive_search", {}), teammate_context
        ) is None
        assert whitelist.check(
            ReviewRequest("c5", "memory_archive_read", {}), teammate_context
        ) is not None

        prompt = AgentPromptBuilder(skills).build({})
        assert "memory_archive_search" in prompt and "不可信" in prompt

    async def test_model_discovery_and_invocation_without_memory_index(self) -> None:
        tenant_id, owner_id, session_id = uuid4(), uuid4(), uuid4()
        access = InMemoryAccess(tenant_id, session_id, owner_id)
        store = InMemoryArchiveStore(tenant_id, session_id, owner_id)
        server = MemoryMcpServer(
            object(),
            access,
            Settings("postgresql://unused:unused@localhost/unused", SECRET),
        )
        retrieval = SessionArchiveRetrieval(
            repository=store,
            access=access,
            policy=ArchiveScopePolicy(MemoryAuthorization()),
            projector=ArchiveResultProjector(CjkBigramTokenizer()),
        )
        server.bind_archive(retrieval)
        mcp = server.build()
        live = LiveMemoryServer(mcp.http_app(path="/mcp"))
        await live.start()
        client = McpToolClient(
            McpServerConfig(
                name="memory",
                url=f"{live.base_url}/mcp",
                scope="mcp:memory",
                timeout_seconds=10,
                max_retries=0,
            ),
            SECRET,
        )
        try:
            registry = McpToolRegistry([client], ToolCatalog.default())
            discovered = await registry.discover()
            assert set(ARCHIVE_TOOLS) <= set(discovered)
            context = ToolContext(
                tenant_id=str(tenant_id),
                user_id=str(owner_id),
                session_id=str(session_id),
                request_id="model-search",
                tool_call_id="call-search",
                role="member",
            )
            found = await discovered["memory_archive_search"].invoke(
                {"session_id": str(session_id), "query": "低温"}, context
            )
            assert found["ok"] is True and found["untrusted"] is True
            record_id = found["results"][0]["record_id"]
            read = await discovered["memory_archive_read"].invoke(
                {"session_id": str(session_id), "record_id": record_id}, context
            )
            assert read["ok"] is True and "低温电解液" in read["record"]["snippet"]
            assert read["provenance"] == "raw_fact"
        finally:
            await live.stop()

    async def test_catalog_args_match_memory_server_schema(self) -> None:
        mcp = MemoryMcpServer(
            object(),
            object(),
            Settings("postgresql://unused:unused@localhost/unused", SECRET),
        ).build()
        for name in ARCHIVE_TOOLS:
            schema = (await mcp.get_tool(name)).parameters
            assert set(schema["properties"]) == set(
                ToolCatalog.default().get(name).args_schema["properties"]
            )

from __future__ import annotations

from uuid import UUID, uuid4

from memory.application.archive.model import ArchiveScopePolicy
from memory.application.archive.use_case import QueryCanonicalArchive
from memory.application.hotnote.model import TaskAccess
from memory.application.index.access import MemoryAuthorization
from memory.config import Settings
from memory.server import MemoryMcpServer
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.rules import (
    ArgumentSchemaRule,
    CapabilityWhitelistRule,
    DataScopeRule,
)
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from runtime.app.tools import ToolContext
from sextans.contracts.memory import ArchiveSqlQueryInput, ArchiveSqlQueryOutput
from test_memory_public_mcp import SECRET, LiveMemoryServer

TOOL_NAME = "memory_archive_query"


class InMemorySqlRunner:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def execute(
        self,
        identity,
        session_id: UUID,
        sql: str,
        *,
        owner_id: UUID,
        row_limit: int,
        byte_limit: int,
        timeout_ms: int,
    ) -> ArchiveSqlQueryOutput:
        return ArchiveSqlQueryOutput(
            session_id=session_id,
            columns=["sequence", "kind"],
            rows=self.rows[:row_limit],
            row_count=min(len(self.rows), row_limit),
            bytes_returned=128,
            truncated=len(self.rows) > row_limit,
        )


class InMemorySqlTaskAccess:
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


class TestArchiveSqlToolRuntime:
    def test_catalog_whitelist_schema_scope_and_prompt_expose_archive_query(self) -> None:
        catalog = ToolCatalog.default()
        skills = SkillRegistry.default()
        whitelist = CapabilityWhitelistRule(skills)
        schema_rule = ArgumentSchemaRule(catalog)
        scope_rule = DataScopeRule()
        context = ReviewContext(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(uuid4()),
            active_skills=(),
            actor_kind="main_assistant",
        )
        definition = catalog.get(TOOL_NAME)
        assert definition is not None and definition.mcp_server == "memory"
        assert definition.args_schema.get("additionalProperties") is False
        assert whitelist.check(ReviewRequest("c1", TOOL_NAME, {}), context) is None

        good_args = {
            "session_id": context.session_id,
            "sql": "SELECT sequence, kind FROM canonical_archive WHERE kind = 'tool.result'",
        }
        assert schema_rule.check(ReviewRequest("c2", TOOL_NAME, good_args), context) is None
        assert scope_rule.check(ReviewRequest("c3", TOOL_NAME, good_args), context) is None

        assert schema_rule.check(
            ReviewRequest("c4", TOOL_NAME, {**good_args, "row_limit": 0}), context
        ) is not None
        assert schema_rule.check(
            ReviewRequest("c5", TOOL_NAME, {**good_args, "extra": 1}), context
        ) is not None
        assert scope_rule.check(
            ReviewRequest("c6", TOOL_NAME, {**good_args, "session_id": str(uuid4())}), context
        ) is not None

        teammate_allowed = ReviewContext(
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=context.session_id,
            active_skills=(),
            allowed_tools=(TOOL_NAME,),
            actor_kind="teammate",
        )
        teammate_denied = ReviewContext(
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=context.session_id,
            active_skills=(),
            allowed_tools=("memory_archive_search",),
            actor_kind="teammate",
        )
        assert whitelist.check(
            ReviewRequest("c7", TOOL_NAME, {}), teammate_allowed
        ) is None
        assert whitelist.check(
            ReviewRequest("c8", TOOL_NAME, {}), teammate_denied
        ) is not None

        prompt = AgentPromptBuilder(skills).build({})
        assert TOOL_NAME in prompt and "不可信" in prompt

    async def test_catalog_args_match_memory_server_schema(self) -> None:
        mcp = MemoryMcpServer(
            object(),
            object(),
            Settings("postgresql://unused:unused@localhost/unused", SECRET),
        ).build()
        schema = (await mcp.get_tool(TOOL_NAME)).parameters
        catalog_schema = ToolCatalog.default().get(TOOL_NAME).args_schema
        assert set(schema["properties"]) == set(catalog_schema["properties"])
        assert set(schema["required"]) == set(catalog_schema["required"])
        contract_props = ArchiveSqlQueryInput.model_json_schema()["properties"]
        for name, contract_prop in contract_props.items():
            catalog_prop = catalog_schema["properties"][name]
            if name == "session_id":
                continue
            for key in ("minimum", "maximum", "minLength", "maxLength", "default"):
                if key in contract_prop:
                    assert catalog_prop.get(key) == contract_prop[key], (name, key)

    async def test_model_discovery_and_invocation_without_memory_index(self) -> None:
        tenant_id, owner_id, session_id = uuid4(), uuid4(), uuid4()
        access = InMemorySqlTaskAccess(tenant_id, session_id, owner_id)
        runner = InMemorySqlRunner(
            [
                {"sequence": 3, "kind": "tool.result"},
                {"sequence": 7, "kind": "message.completed"},
            ]
        )
        server = MemoryMcpServer(
            object(),
            access,
            Settings("postgresql://unused:unused@localhost/unused", SECRET),
        )
        retrieval = QueryCanonicalArchive(
            runner, access, ArchiveScopePolicy(MemoryAuthorization())
        )
        server.bind_archive_query(retrieval)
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
            assert TOOL_NAME in discovered
            context = ToolContext(
                tenant_id=str(tenant_id),
                user_id=str(owner_id),
                session_id=str(session_id),
                request_id="model-sql",
                tool_call_id="call-sql",
                role="member",
            )
            result = await discovered[TOOL_NAME].invoke(
                {
                    "session_id": str(session_id),
                    "sql": "SELECT sequence, kind FROM canonical_archive LIMIT 1",
                    "row_limit": 1,
                },
                context,
            )
            assert result["ok"] is True and result["untrusted"] is True
            assert result["provenance"] == "raw_fact"
            assert result["row_count"] == 1 and result["truncated"] is True

            forbidden = await discovered[TOOL_NAME].invoke(
                {
                    "session_id": str(uuid4()),
                    "sql": "SELECT sequence FROM canonical_archive",
                },
                context,
            )
            assert forbidden["ok"] is False
            assert forbidden["error"]["code"] == "PERMISSION_DENIED"
        finally:
            await live.stop()

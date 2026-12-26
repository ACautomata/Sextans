from __future__ import annotations

from pathlib import Path
from uuid import UUID

import httpx
import pytest
from compound.adapter.importers.source import FileCompoundReader
from compound.application.compound.use_case import ImportCompounds
from mcp.shared.exceptions import MCPError
from sextans.contracts import (
    GetCompoundOutput,
    MCPErrorEnvelope,
    SearchCompoundsOutput,
)

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")
SEED_CSV = Path(__file__).resolve().parents[1] / "src" / "compound" / "seed" / "compounds.csv"


class TestCompoundToolHandlers:
    """Compound library MCP tool behavior."""

    async def seed(self, repository, tenant_id: UUID = TENANT_A) -> None:
        await ImportCompounds(repository, FileCompoundReader()).execute(tenant_id, str(SEED_CSV))

    def payload(self, result) -> dict:
        assert result.structured_content is not None, result.content
        return result.structured_content

    async def test_tools_list_exposes_compound_library_tools(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = await client.list_tools()
        names = {tool.name for tool in tools}
        assert {"search_compounds", "get_compound", "import_compounds"} <= names
        search = next(tool for tool in tools if tool.name == "search_compounds")
        assert search.description
        assert set(search.input_schema["properties"]) == {"query", "filters", "top_k"}
        assert search.input_schema["required"] == ["query"]

    async def test_search_compounds_returns_structured_result_and_summary(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "search_compounds", {"query": "丙烷磺酸内酯", "top_k": 5}
            )
        assert result.is_error is False
        data = self.payload(result)
        parsed = SearchCompoundsOutput.model_validate(data)
        assert parsed.ok is True
        assert parsed.schema_version == "1"
        assert parsed.total >= 1
        assert parsed.items[0].name == "1,3-丙烷磺酸内酯"
        assert parsed.items[0].cas_number == "1120-71-4"
        assert "丙烷磺酸内酯" in parsed.summary

    async def test_search_compounds_filters_by_property_range(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "search_compounds",
                {
                    "query": "碳酸",
                    "filters": {"property_ranges": {"homo_ev": {"max": -7.0}}},
                    "top_k": 10,
                },
            )
        parsed = SearchCompoundsOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert all(item.properties["homo_ev"] <= -7.0 for item in parsed.items)

    async def test_search_compounds_no_results_is_not_an_error(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp("search_compounds", {"query": "完全不存在的化合物"})
        assert result.is_error is False
        parsed = SearchCompoundsOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.items == []
        assert parsed.total == 0

    async def test_search_compounds_invalid_input_returns_error_envelope(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            for args in (
                {"query": ""},
                {"query": "丙烷", "top_k": 0},
                {"query": "丙烷", "filters": {"unknown_filter": 1}},
            ):
                result = await client.call_tool_mcp("search_compounds", args)
                assert result.is_error is False
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "INVALID_INPUT"
                assert envelope.error.retryable is False
                assert envelope.error.message

    async def test_get_compound_found_and_not_found(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            search = await client.call_tool_mcp("search_compounds", {"query": "1120-71-4"})
            compound_id = (
                SearchCompoundsOutput.model_validate(self.payload(search)).items[0].compound_id
            )
            found = await client.call_tool_mcp("get_compound", {"compound_id": compound_id})
            missing = await client.call_tool_mcp(
                "get_compound", {"compound_id": "0190f000-0000-7000-8000-00000000ffff"}
            )
            invalid = await client.call_tool_mcp("get_compound", {"compound_id": "  "})
        parsed = GetCompoundOutput.model_validate(self.payload(found))
        assert parsed.ok is True
        assert parsed.compound.compound_id == compound_id
        assert parsed.compound.name
        assert parsed.summary

        not_found = MCPErrorEnvelope.model_validate(self.payload(missing))
        assert not_found.error.code == "NOT_FOUND"
        assert not_found.error.retryable is False

        invalid_envelope = MCPErrorEnvelope.model_validate(self.payload(invalid))
        assert invalid_envelope.error.code == "INVALID_INPUT"

    async def test_tenant_isolation_uses_jwt_tenant(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository, TENANT_A)
        async with open_client(mcp_server.base_url, issue_token(TENANT_B)) as client:
            result = await client.call_tool_mcp("search_compounds", {"query": "丙烷"})
        parsed = SearchCompoundsOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.items == []

    async def test_missing_or_invalid_token_is_rejected(
        self, mcp_server, issue_token, open_client
    ) -> None:
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, None) as client:
                await client.list_tools()
        wrong_scope = issue_token(scope="runtime:run")
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, wrong_scope) as client:
                await client.list_tools()
        expired = issue_token(ttl_seconds=-10)
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, expired) as client:
                await client.list_tools()

    async def test_import_compounds_tool_imports_csv(
        self, mcp_server, repository, tmp_path: Path, issue_token, open_client
    ) -> None:
        csv_path = tmp_path / "tool.csv"
        csv_path.write_text(
            "name,cas_number,smiles,molecular_formula,molecular_weight,properties,source\n"
            '硫酸乙烯酯,1072-53-3,O=S1(=O)OCCO1,C2H4O4S,124.12,"{""homo_ev"": -6.9}",tool\n',
            encoding="utf-8",
        )
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp("import_compounds", {"source": str(csv_path)})
        data = self.payload(result)
        assert data["ok"] is True
        assert data["imported"] == 1
        assert data["total"] == 1

    async def test_health_and_ready_endpoints(self, mcp_server) -> None:
        async with httpx.AsyncClient(base_url=mcp_server.base_url) as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert ready.status_code == 200
        assert ready.json()["checks"]["postgres"] == "ok"

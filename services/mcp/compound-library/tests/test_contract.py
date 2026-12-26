from __future__ import annotations

from pathlib import Path
from uuid import UUID

from compound.adapter.importers.source import FileCompoundReader
from compound.application.compound.use_case import ImportCompounds
from sextans.contracts import (
    SCHEMA_VERSION,
    GetCompoundInput,
    GetCompoundOutput,
    ImportCompoundsInput,
    ImportCompoundsOutput,
    MCPErrorEnvelope,
    SearchCompoundsInput,
    SearchCompoundsOutput,
)

TENANT = UUID("0190f000-0000-7000-8000-0000000000a1")
SEED_CSV = Path(__file__).resolve().parents[1] / "src" / "compound" / "seed" / "compounds.csv"


class TestCompoundContract:
    """Compound library MCP tool contracts."""

    async def test_tool_input_schemas_match_contract_models(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}

        expectations = {
            "search_compounds": SearchCompoundsInput,
            "get_compound": GetCompoundInput,
            "import_compounds": ImportCompoundsInput,
        }
        for name, model in expectations.items():
            schema = tools[name].input_schema
            contract = model.model_json_schema()
            assert set(schema["properties"]) == set(contract["properties"]), name
            assert set(schema.get("required", [])) == set(contract.get("required", [])), name

    async def test_tool_outputs_validate_against_contracts(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await ImportCompounds(repository, FileCompoundReader()).execute(TENANT, str(SEED_CSV))
        async with open_client(mcp_server.base_url, issue_token()) as client:
            search = await client.call_tool_mcp("search_compounds", {"query": "丙烷"})
            item = SearchCompoundsOutput.model_validate(search.structured_content)
            assert item.schema_version == SCHEMA_VERSION
            found = await client.call_tool_mcp(
                "get_compound", {"compound_id": item.items[0].compound_id}
            )
            GetCompoundOutput.model_validate(found.structured_content)
            missing = await client.call_tool_mcp(
                "get_compound", {"compound_id": "0190f000-0000-7000-8000-00000000ffff"}
            )
            MCPErrorEnvelope.model_validate(missing.structured_content)
            imported = await client.call_tool_mcp("import_compounds", {"source": str(SEED_CSV)})
            output = ImportCompoundsOutput.model_validate(imported.structured_content)
            assert output.schema_version == SCHEMA_VERSION

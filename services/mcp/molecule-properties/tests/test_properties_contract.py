from __future__ import annotations

from sextans.contracts import (
    SCHEMA_VERSION,
    ComputePropertiesInput,
    ComputePropertiesOutput,
    MCPErrorEnvelope,
    RankCandidatesInput,
    RankCandidatesOutput,
)


class TestPropertiesContract:
    """Molecule properties MCP tool contracts."""

    async def test_tool_input_schemas_match_contract_models(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        expectations = {
            "compute_properties": ComputePropertiesInput,
            "rank_candidates": RankCandidatesInput,
        }
        for name, model in expectations.items():
            schema = tools[name].input_schema
            contract = model.model_json_schema()
            assert set(schema["properties"]) == set(contract["properties"]), name
            assert set(schema.get("required", [])) == set(contract.get("required", [])), name

    async def test_tool_outputs_validate_against_contracts(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            computed = await client.call_tool_mcp(
                "compute_properties",
                {"smiles": ["CCO"], "properties": ["molecular_weight", "logp"]},
            )
            output = ComputePropertiesOutput.model_validate(computed.structured_content)
            assert output.schema_version == SCHEMA_VERSION

            ranked = await client.call_tool_mcp(
                "rank_candidates",
                {
                    "candidates": [
                        {"molecule_id": "M-001", "smiles": "CCO"},
                        {"molecule_id": "M-002", "smiles": "c1ccccc1"},
                    ],
                    "criteria": {"weights": {"molecular_weight": 1.0}},
                },
            )
            RankCandidatesOutput.model_validate(ranked.structured_content)

            invalid = await client.call_tool_mcp(
                "compute_properties", {"smiles": ["CCO"], "properties": ["nope"]}
            )
            MCPErrorEnvelope.model_validate(invalid.structured_content)

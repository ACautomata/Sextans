from __future__ import annotations

from pathlib import Path
from uuid import UUID

from formulation.application.formulation.seed import SeedFormulation
from sextans.contracts import (
    SCHEMA_VERSION,
    FindSimilarFormulationsInput,
    FindSimilarFormulationsOutput,
    MCPErrorEnvelope,
    ValidateFormulationInput,
    ValidateFormulationOutput,
)

TENANT = UUID("0190f000-0000-7000-8000-0000000000a1")
SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "formulation" / "seed"
VALID_COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
]


class TestFormulationContract:
    """Formulation rules MCP tool contracts."""

    async def test_tool_input_schemas_match_contract_models(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}

        expectations = {
            "validate_formulation": ValidateFormulationInput,
            "find_similar_formulations": FindSimilarFormulationsInput,
        }
        for name, model in expectations.items():
            schema = tools[name].input_schema
            contract = model.model_json_schema()
            assert set(schema["properties"]) == set(contract["properties"]), name
            assert set(schema.get("required", [])) == set(contract.get("required", [])), name

    async def test_tool_outputs_validate_against_contracts(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await SeedFormulation(repository).execute(
            TENANT, SEED_DIR / "rules.json", SEED_DIR / "formulations.json"
        )
        async with open_client(mcp_server.base_url, issue_token()) as client:
            validated = await client.call_tool_mcp(
                "validate_formulation",
                {
                    "components": VALID_COMPONENTS,
                    "process_params": {"water_content_ppm": 12},
                },
            )
            output = ValidateFormulationOutput.model_validate(validated.structured_content)
            assert output.schema_version == SCHEMA_VERSION
            similar = await client.call_tool_mcp(
                "find_similar_formulations", {"spec": {"components": VALID_COMPONENTS}}
            )
            FindSimilarFormulationsOutput.model_validate(similar.structured_content)
            invalid = await client.call_tool_mcp("validate_formulation", {"components": []})
            MCPErrorEnvelope.model_validate(invalid.structured_content)

    async def test_validation_metadata_preserves_legacy_business_data(
        self, mcp_server, repository, issue_token, open_client
    ):
        await SeedFormulation(repository).execute(
            TENANT, SEED_DIR / "rules.json", SEED_DIR / "formulations.json"
        )
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "validate_formulation",
                {"components": VALID_COMPONENTS, "process_params": {"water_content_ppm": 12}},
            )
        assert result.structured_content["ok"] is True
        assert result.meta["sextans"]["schema_version"] == "mcp.tool-result.v1"
        declaration = result.meta["sextans"]["declarations"][0]
        assert declaration["type"] == "domain.validation.completed"
        assert (
            declaration["facts"]["input_hash"]
            == result.structured_content["validation"]["input_hash"]
        )
        assert declaration["rule_set_version"]
        assert declaration["scope"] == result.structured_content["validation"]["scope"]

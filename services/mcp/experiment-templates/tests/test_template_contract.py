from __future__ import annotations

from pathlib import Path
from uuid import UUID

from sextans.contracts import (
    SCHEMA_VERSION,
    ListTemplatesOutput,
    MCPErrorEnvelope,
    RenderExperimentPlanInput,
    RenderExperimentPlanOutput,
)
from templates.application.template.seed import SeedTemplates

TENANT = UUID("0190f000-0000-7000-8000-0000000000c1")
SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "templates" / "seed" / "templates"
PARAMS = {
    "formulation_name": "高镍三元电解液候选配方 A",
    "components": [{"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.3}],
    "process_params": {"temperature_c": 45},
}


class TestTemplateContract:
    """Experiment template MCP tool contracts."""

    async def test_tool_input_schemas_match_contract_models(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        schema = tools["render_experiment_plan"].input_schema
        contract = RenderExperimentPlanInput.model_json_schema()
        assert set(schema["properties"]) == set(contract["properties"])
        assert set(schema.get("required", [])) == set(contract.get("required", []))

    async def test_tool_outputs_validate_against_contracts(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await SeedTemplates(repository).execute(TENANT, SEED_DIR)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            listed = await client.call_tool_mcp("list_templates", {})
            output = ListTemplatesOutput.model_validate(listed.structured_content)
            assert output.schema_version == SCHEMA_VERSION
            rendered = await client.call_tool_mcp(
                "render_experiment_plan",
                {"template_id": "electrolyte_preparation", "params": PARAMS},
            )
            RenderExperimentPlanOutput.model_validate(rendered.structured_content)
            invalid = await client.call_tool_mcp(
                "render_experiment_plan",
                {"template_id": "electrolyte_preparation", "params": {}},
            )
            MCPErrorEnvelope.model_validate(invalid.structured_content)

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import httpx
import pytest
from mcp.shared.exceptions import MCPError
from sextans.contracts import (
    ArtifactPayloadRules,
    ExperimentPlanPayload,
    ListTemplatesOutput,
    MCPErrorEnvelope,
    RenderExperimentPlanOutput,
)
from templates.application.template.seed import SeedTemplates

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000c1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000c2")
SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "templates" / "seed" / "templates"

FORMULATION_PARAMS = {
    "formulation_name": "高镍三元电解液候选配方 A",
    "components": [
        {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
        {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
        {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
        {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
    ],
    "process_params": {"temperature_c": 45, "water_content_ppm": 12, "mixing_time_min": 30},
    "batch_size_g": 100,
    "evidence_refs": ["P-1"],
}


class TestTemplateToolHandlers:
    """Experiment template MCP tool behavior."""

    async def seed(self, repository, tenant_id: UUID = TENANT_A) -> None:
        await SeedTemplates(repository).execute(tenant_id, SEED_DIR)

    def payload(self, result) -> dict:
        assert result.structured_content is not None, result.content
        return result.structured_content

    async def test_tools_list_exposes_template_tools(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = await client.list_tools()
        names = {tool.name for tool in tools}
        assert {"list_templates", "render_experiment_plan"} <= names
        listed = next(tool for tool in tools if tool.name == "list_templates")
        assert listed.description
        assert listed.input_schema.get("properties", {}) == {}
        render = next(tool for tool in tools if tool.name == "render_experiment_plan")
        assert render.description
        assert set(render.input_schema["properties"]) == {"template_id", "params"}
        assert set(render.input_schema["required"]) == {"template_id", "params"}

    async def test_list_templates_without_seed_is_ok_and_empty(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp("list_templates", {})
        parsed = ListTemplatesOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.items == []
        assert parsed.total == 0
        assert "暂无" in parsed.summary

    async def test_list_templates_returns_latest_active_version_per_template(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp("list_templates", {})
        parsed = ListTemplatesOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.total == 2
        by_id = {item.template_id: item for item in parsed.items}
        assert by_id["electrolyte_preparation"].version == 2
        assert by_id["electrolyte_preparation"].name == "电解液配制实验方案"
        assert by_id["electrode_slurry_preparation"].version == 1
        assert [p.name for p in by_id["electrolyte_preparation"].parameters] == [
            "formulation_name",
            "batch_size_g",
            "objective",
            "target_water_ppm",
        ]
        assert "2 个" in parsed.summary

    async def test_render_experiment_plan_returns_experiment_plan_artifact_card(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "render_experiment_plan",
                {"template_id": "electrolyte_preparation", "params": FORMULATION_PARAMS},
            )
        parsed = RenderExperimentPlanOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.template_id == "electrolyte_preparation"
        assert parsed.template_version == 2
        card = parsed.artifact_card
        assert card.artifact_type.value == "experiment_plan"
        assert card.title == "实验方案：高镍三元电解液候选配方 A"
        plan = ExperimentPlanPayload.model_validate(card.payload)
        assert [section.title for section in plan.sections][-1] == "质量检验"
        assert len(plan.steps) == 5
        assert len(plan.bill_of_materials) == 4
        assert plan.bill_of_materials[0].amount == 30.0
        assert plan.bill_of_materials[3].role == "锂盐"
        assert plan.evidence_refs == ["P-1"]
        assert "通过" not in parsed.summary
        assert "实验方案" in parsed.summary

    async def test_render_experiment_plan_can_pin_an_older_version(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "render_experiment_plan",
                {"template_id": "electrolyte_preparation@1", "params": FORMULATION_PARAMS},
            )
        parsed = RenderExperimentPlanOutput.model_validate(self.payload(result))
        assert parsed.template_version == 1
        plan = ExperimentPlanPayload.model_validate(parsed.artifact_card.payload)
        assert len(plan.sections) == 4
        assert len(plan.steps) == 4

    async def test_render_experiment_plan_unknown_template_returns_not_found(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            for template_id in ("missing_template", "electrolyte_preparation@9"):
                result = await client.call_tool_mcp(
                    "render_experiment_plan", {"template_id": template_id, "params": {}}
                )
                assert result.is_error is False
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "NOT_FOUND"
                assert envelope.error.retryable is False

    async def test_render_experiment_plan_invalid_input_returns_error_envelope(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            cases = [
                {"template_id": "electrolyte_preparation", "params": {}},
                {"template_id": "electrolyte_preparation", "params": {"formulation_name": 123}},
                {
                    "template_id": "electrolyte_preparation",
                    "params": {"formulation_name": "A", "batch_size_g": "many"},
                },
                {"template_id": "", "params": {}},
                {"template_id": "electrolyte_preparation@x", "params": {}},
            ]
            for args in cases:
                result = await client.call_tool_mcp("render_experiment_plan", args)
                assert result.is_error is False
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "INVALID_INPUT"
                assert envelope.error.retryable is False
                assert envelope.error.message

    async def test_render_experiment_plan_rejects_payload_outside_shared_ranges(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        params = {
            **FORMULATION_PARAMS,
            "components": [
                {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 1.5},
            ],
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "render_experiment_plan",
                {"template_id": "electrolyte_preparation", "params": params},
            )
        assert result.is_error is False
        envelope = MCPErrorEnvelope.model_validate(self.payload(result))
        assert envelope.ok is False
        assert envelope.error.code == "INVALID_INPUT"
        assert envelope.error.retryable is False
        assert envelope.error.message == "ratio must be <= 1"
        assert "Traceback" not in envelope.error.message
        assert envelope.error.details["artifact_type"] == "experiment_plan"
        assert envelope.error.details["violations"][0]["path"] == "bill_of_materials[0].ratio"
        assert envelope.error.details["violations"][0]["rule"] == "maximum"

    async def test_render_experiment_plan_output_passes_shared_payload_rules(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "render_experiment_plan",
                {"template_id": "electrolyte_preparation", "params": FORMULATION_PARAMS},
            )
        parsed = RenderExperimentPlanOutput.model_validate(self.payload(result))
        ArtifactPayloadRules().validate("experiment_plan", parsed.artifact_card.payload)

    async def test_tenant_isolation_uses_jwt_tenant(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository, TENANT_A)
        async with open_client(mcp_server.base_url, issue_token(TENANT_B)) as client:
            listed = await client.call_tool_mcp("list_templates", {})
            rendered = await client.call_tool_mcp(
                "render_experiment_plan",
                {"template_id": "electrolyte_preparation", "params": FORMULATION_PARAMS},
            )
        parsed_list = ListTemplatesOutput.model_validate(self.payload(listed))
        assert parsed_list.ok is True
        assert parsed_list.items == []
        envelope = MCPErrorEnvelope.model_validate(self.payload(rendered))
        assert envelope.ok is False
        assert envelope.error.code == "NOT_FOUND"

    async def test_missing_or_invalid_token_is_rejected(
        self, mcp_server, issue_token, open_client
    ) -> None:
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, None) as client:
                await client.list_tools()
        wrong_scope = issue_token(scope="mcp:formulation")
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, wrong_scope) as client:
                await client.list_tools()
        expired = issue_token(ttl_seconds=-10)
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, expired) as client:
                await client.list_tools()

    async def test_health_and_ready_endpoints(self, mcp_server) -> None:
        async with httpx.AsyncClient(base_url=mcp_server.base_url) as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert ready.status_code == 200
        assert ready.json()["checks"]["postgres"] == "ok"

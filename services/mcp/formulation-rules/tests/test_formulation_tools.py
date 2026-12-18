from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from formulation.application.formulation.seed import SeedFormulation
from mcp.shared.exceptions import MCPError
from sextans_contracts import (
    FindSimilarFormulationsOutput,
    FormulationCandidatesPayload,
    MCPErrorEnvelope,
    ValidateFormulationOutput,
)

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")
SEED_DIR = Path(__file__).resolve().parents[1] / "src" / "formulation" / "seed"

VALID_COMPONENTS = [
    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
]


async def seed(repository, tenant_id: UUID = TENANT_A) -> None:
    await SeedFormulation(repository).execute(
        tenant_id, SEED_DIR / "rules.json", SEED_DIR / "formulations.json"
    )


def payload(result) -> dict:
    assert result.structured_content is not None, result.content
    return result.structured_content


async def test_tools_list_exposes_formulation_rules_tools(
    mcp_server, issue_token, open_client
) -> None:
    async with open_client(mcp_server.base_url, issue_token()) as client:
        tools = await client.list_tools()
    names = {tool.name for tool in tools}
    assert {"validate_formulation", "find_similar_formulations"} <= names
    validate = next(tool for tool in tools if tool.name == "validate_formulation")
    assert validate.description
    assert set(validate.input_schema["properties"]) == {
        "components",
        "process_params",
        "name",
    }
    assert validate.input_schema["required"] == ["components"]
    similar = next(tool for tool in tools if tool.name == "find_similar_formulations")
    assert similar.description
    assert set(similar.input_schema["properties"]) == {"spec"}
    assert similar.input_schema["required"] == ["spec"]


async def test_validate_formulation_passes_and_returns_candidate_artifact_card(
    mcp_server, repository, issue_token, open_client
) -> None:
    await seed(repository)
    async with open_client(mcp_server.base_url, issue_token()) as client:
        result = await client.call_tool_mcp(
            "validate_formulation",
            {
                "components": VALID_COMPONENTS,
                "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                "name": "高镍三元电解液候选配方 A",
            },
        )
    assert result.is_error is False
    parsed = ValidateFormulationOutput.model_validate(payload(result))
    assert parsed.ok is True
    assert parsed.passed is True
    assert parsed.report.rules_checked == 10
    assert parsed.report.errors == 0
    assert parsed.report.warnings == 0
    assert parsed.artifact_card is not None
    assert parsed.artifact_card.artifact_type.value == "formulation_candidates"
    assert parsed.artifact_card.title == "候选配方：高镍三元电解液候选配方 A"
    card_payload = FormulationCandidatesPayload.model_validate(parsed.artifact_card.payload)
    candidate = card_payload.candidates[0]
    assert candidate.name == "高镍三元电解液候选配方 A"
    assert len(candidate.components) == 4
    assert candidate.components[0].ratio == 0.3
    assert candidate.process_params == {"temperature_c": 45, "water_content_ppm": 12}
    assert candidate.validation_report.passed is True
    assert {finding.category for finding in candidate.validation_report.findings} >= {
        "compatibility",
        "safety",
        "cost",
        "regulatory",
    }
    assert "通过" in parsed.summary


async def test_validate_formulation_failure_returns_report_without_artifact_card(
    mcp_server, repository, issue_token, open_client
) -> None:
    await seed(repository)
    async with open_client(mcp_server.base_url, issue_token()) as client:
        result = await client.call_tool_mcp(
            "validate_formulation",
            {
                "components": [
                    {"name": "碳酸丙烯酯", "role": "solvent", "ratio": 0.50},
                    {"name": "全氟辛酸", "role": "additive", "ratio": 0.10},
                ],
                "process_params": {"water_content_ppm": 50},
                "name": "不合规配方",
            },
        )
    parsed = ValidateFormulationOutput.model_validate(payload(result))
    assert parsed.ok is True
    assert parsed.passed is False
    assert parsed.artifact_card is None
    failed = {
        finding.rule_key
        for finding in parsed.report.findings
        if not finding.passed
    }
    assert "ratio.sum" in failed
    assert "compatibility.pc_limit" in failed
    assert "regulatory.forbidden_substance" in failed
    assert "safety.water_content_max" in failed
    assert "未通过" in parsed.summary


async def test_validate_formulation_invalid_input_returns_error_envelope(
    mcp_server, repository, issue_token, open_client
) -> None:
    await seed(repository)
    async with open_client(mcp_server.base_url, issue_token()) as client:
        for args in (
            {"components": []},
            {"components": [{"name": "碳酸乙烯酯", "ratio": 2.0}]},
            {"components": [{"name": "碳酸乙烯酯", "ratio": 1.0}], "name": "   "},
            {"components": [{"name": "", "ratio": 1.0}]},
        ):
            result = await client.call_tool_mcp("validate_formulation", args)
            assert result.is_error is False
            envelope = MCPErrorEnvelope.model_validate(payload(result))
            assert envelope.ok is False
            assert envelope.error.code == "INVALID_INPUT"
            assert envelope.error.retryable is False
            assert envelope.error.message


async def test_find_similar_formulations_ranks_matches(
    mcp_server, repository, issue_token, open_client
) -> None:
    await seed(repository)
    async with open_client(mcp_server.base_url, issue_token()) as client:
        result = await client.call_tool_mcp(
            "find_similar_formulations",
            {
                "spec": {
                    "components": VALID_COMPONENTS,
                    "process_params": {"temperature_c": 45, "water_content_ppm": 12},
                }
            },
        )
    parsed = FindSimilarFormulationsOutput.model_validate(payload(result))
    assert parsed.ok is True
    assert parsed.total >= 1
    assert parsed.items[0].name == "高镍三元电解液基准配方"
    assert parsed.items[0].similarity == pytest.approx(1.0)
    assert "共享 4 个组分" in parsed.items[0].match_reason
    assert parsed.items[0].components[0].name == "碳酸乙烯酯"
    assert parsed.items[0].process_params["temperature_c"] == 45
    assert "相似配方" in parsed.summary


async def test_find_similar_formulations_no_results_is_not_an_error(
    mcp_server, repository, issue_token, open_client
) -> None:
    await seed(repository)
    async with open_client(mcp_server.base_url, issue_token()) as client:
        result = await client.call_tool_mcp(
            "find_similar_formulations",
            {"spec": {"components": [{"name": "不存在的组分", "role": "solvent", "ratio": 1.0}]}},
        )
    parsed = FindSimilarFormulationsOutput.model_validate(payload(result))
    assert parsed.ok is True
    assert parsed.items == []
    assert parsed.total == 0
    assert "未找到" in parsed.summary


async def test_find_similar_formulations_invalid_spec_returns_error_envelope(
    mcp_server, repository, issue_token, open_client
) -> None:
    await seed(repository)
    async with open_client(mcp_server.base_url, issue_token()) as client:
        for spec in (
            {},
            {"components": []},
            {"components": [], "process_params": {}},
            {"components": [{"name": "碳酸乙烯酯", "ratio": 2.0}]},
            {"components": [{"name": "碳酸乙烯酯", "ratio": 1.0}], "bogus": 1},
        ):
            result = await client.call_tool_mcp("find_similar_formulations", {"spec": spec})
            assert result.is_error is False
            envelope = MCPErrorEnvelope.model_validate(payload(result))
            assert envelope.ok is False
            assert envelope.error.code == "INVALID_INPUT"


async def test_tenant_isolation_uses_jwt_tenant(
    mcp_server, repository, issue_token, open_client
) -> None:
    await seed(repository, TENANT_A)
    async with open_client(mcp_server.base_url, issue_token(TENANT_B)) as client:
        similar = await client.call_tool_mcp(
            "find_similar_formulations",
            {"spec": {"components": VALID_COMPONENTS}},
        )
        validated = await client.call_tool_mcp(
            "validate_formulation",
            {"components": VALID_COMPONENTS, "process_params": {"water_content_ppm": 12}},
        )
    parsed_similar = FindSimilarFormulationsOutput.model_validate(payload(similar))
    assert parsed_similar.ok is True
    assert parsed_similar.items == []
    parsed_validate = ValidateFormulationOutput.model_validate(payload(validated))
    assert parsed_validate.report.rules_checked == 0


async def test_missing_or_invalid_token_is_rejected(mcp_server, issue_token, open_client) -> None:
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


async def test_health_and_ready_endpoints(mcp_server) -> None:
    import httpx

    async with httpx.AsyncClient(base_url=mcp_server.base_url) as client:
        health = await client.get("/healthz")
        ready = await client.get("/readyz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert ready.status_code == 200
    assert ready.json()["checks"]["postgres"] == "ok"

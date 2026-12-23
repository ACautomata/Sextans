from __future__ import annotations

import pytest
from uuid import UUID
from mcp.shared.exceptions import MCPError
from sextans_contracts import (
    ComputePropertiesOutput,
    MCPErrorEnvelope,
    RankCandidatesOutput,
)

CANDIDATES = [
    {
        "molecule_id": "M-001",
        "name": "1,3-丙烷磺酸内酯",
        "smiles": "O=S1(=O)CCCO1",
        "properties": {"homo_ev": -6.8, "logp": -0.2},
    },
    {
        "molecule_id": "M-002",
        "name": "碳酸乙烯酯",
        "smiles": "C1COC(=O)O1",
        "properties": {"homo_ev": -7.1, "logp": -0.3},
    },
]


def payload(result) -> dict:
    assert result.structured_content is not None, result.content
    return result.structured_content


async def test_tools_list_exposes_property_tools(mcp_server, issue_token, open_client) -> None:
    async with open_client(mcp_server.base_url, issue_token()) as client:
        tools = await client.list_tools()
    names = {tool.name for tool in tools}
    assert {"compute_properties", "rank_candidates"} <= names
    compute = next(tool for tool in tools if tool.name == "compute_properties")
    assert compute.description
    assert set(compute.input_schema["properties"]) == {"smiles", "properties"}
    assert set(compute.input_schema["required"]) == {"smiles", "properties"}
    rank = next(tool for tool in tools if tool.name == "rank_candidates")
    assert set(rank.input_schema["properties"]) == {"candidates", "criteria"}
    assert set(rank.input_schema["required"]) == {"candidates", "criteria"}


async def test_compute_properties_returns_structured_results_and_summary(
    mcp_server, issue_token, open_client
) -> None:
    async with open_client(mcp_server.base_url, issue_token()) as client:
        result = await client.call_tool_mcp(
            "compute_properties",
            {
                "smiles": ["CCO", "c1ccccc1", "not-a-smiles"],
                "properties": ["molecular_weight", "homo_ev", "lumo_ev", "logp"],
            },
        )
    assert result.is_error is False
    parsed = ComputePropertiesOutput.model_validate(payload(result))
    assert parsed.ok is True
    assert parsed.schema_version == "1"
    assert parsed.valid_count == 2
    assert parsed.invalid_count == 1
    assert parsed.results[0].molecular_formula == "C2H6O"
    assert parsed.results[0].molecular_weight == pytest.approx(46.07, abs=0.02)
    assert set(parsed.results[0].properties) == {
        "molecular_weight",
        "homo_ev",
        "lumo_ev",
        "logp",
    }
    assert parsed.results[2].valid is False
    assert "3" in parsed.summary


async def test_compute_properties_invalid_input_returns_error_envelope(
    mcp_server, issue_token, open_client
) -> None:
    async with open_client(mcp_server.base_url, issue_token()) as client:
        for args in (
            {"smiles": [], "properties": ["logp"]},
            {"smiles": ["CCO"], "properties": []},
            {"smiles": ["CCO"], "properties": ["unknown_property"]},
        ):
            result = await client.call_tool_mcp("compute_properties", args)
            assert result.is_error is False
            envelope = MCPErrorEnvelope.model_validate(payload(result))
            assert envelope.ok is False
            assert envelope.error.code == "INVALID_INPUT"
            assert envelope.error.retryable is False
            assert envelope.error.message


async def test_compute_properties_is_deterministic_across_calls(
    mcp_server, issue_token, open_client
) -> None:
    args = {"smiles": ["O=S1(=O)CCCO1"], "properties": ["homo_ev", "lumo_ev", "logp"]}
    async with open_client(mcp_server.base_url, issue_token()) as client:
        first = payload(await client.call_tool_mcp("compute_properties", args))
        second = payload(await client.call_tool_mcp("compute_properties", args))
    assert first == second


async def test_rank_candidates_returns_ranked_list_and_artifact_card(
    mcp_server, issue_token, open_client
) -> None:
    async with open_client(mcp_server.base_url, issue_token()) as client:
        result = await client.call_tool_mcp(
            "rank_candidates",
            {
                "candidates": CANDIDATES,
                "criteria": {"weights": {"homo_ev": -1.0, "logp": -0.5}, "top_k": 5},
            },
        )
    assert result.is_error is False
    parsed = RankCandidatesOutput.model_validate(payload(result))
    assert parsed.ok is True
    assert [item.molecule_id for item in parsed.ranked] == ["M-002", "M-001"]
    assert parsed.ranked[0].rationale
    assert parsed.artifact_card is not None
    assert parsed.artifact_card.artifact_type == "molecule_candidates"
    assert parsed.artifact_card.refs == []
    assert parsed.artifact_card.payload["candidates"][0]["molecule_id"] == "M-002"
    assert "M-002" in parsed.summary


async def test_rank_candidates_no_results_is_not_an_error(
    mcp_server, issue_token, open_client
) -> None:
    async with open_client(mcp_server.base_url, issue_token()) as client:
        result = await client.call_tool_mcp(
            "rank_candidates",
            {
                "candidates": CANDIDATES,
                "criteria": {
                    "weights": {"homo_ev": -1.0},
                    "ranges": {"homo_ev": {"max": -9.0}},
                },
            },
        )
    assert result.is_error is False
    parsed = RankCandidatesOutput.model_validate(payload(result))
    assert parsed.ok is True
    assert parsed.ranked == []
    assert parsed.artifact_card is None
    assert len(parsed.excluded) == 2


async def test_rank_candidates_invalid_input_returns_error_envelope(
    mcp_server, issue_token, open_client
) -> None:
    async with open_client(mcp_server.base_url, issue_token()) as client:
        for args in (
            {"candidates": [], "criteria": {"weights": {"homo_ev": 1.0}}},
            {"candidates": CANDIDATES, "criteria": {"weights": {}}},
            {"candidates": CANDIDATES, "criteria": {"weights": {"nope": 1.0}}},
        ):
            result = await client.call_tool_mcp("rank_candidates", args)
            assert result.is_error is False
            envelope = MCPErrorEnvelope.model_validate(payload(result))
            assert envelope.ok is False
            assert envelope.error.code == "INVALID_INPUT"


async def test_missing_or_invalid_token_is_rejected(mcp_server, issue_token, open_client) -> None:
    with pytest.raises(MCPError):
        async with open_client(mcp_server.base_url, None) as client:
            await client.list_tools()
    wrong_scope = issue_token(scope="mcp:compound")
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
    assert ready.json()["status"] == "ok"


async def test_atomic_molecule_publication_is_idempotent_and_report_is_tenant_scoped(
    mcp_server, issue_token, open_client
) -> None:
    args = {
        "candidates": [
            {"molecule_id": "M-1", "smiles": "CCO", "properties": {"molecular_weight": 1.0}}
        ],
        "criteria": {"weights": {"molecular_weight": 1.0}},
        "operation_id": "molecule-operation-127",
    }
    async with open_client(mcp_server.base_url, issue_token()) as client:
        first = await client.call_tool_mcp("publish_ranked_candidates", args)
        repeated = await client.call_tool_mcp("publish_ranked_candidates", args)
    output = RankCandidatesOutput.model_validate(payload(first))
    assert output.validation.status == "passed_with_warnings"
    assert output.artifact_card.validation.artifact_id == str(output.artifact_card.artifact_id)
    assert RankCandidatesOutput.model_validate(payload(repeated)).validation.validation_id == output.validation.validation_id
    async with open_client(mcp_server.base_url, issue_token()) as client:
        fetched = await client.call_tool_mcp(
            "get_validation_report", {"validation_id": output.validation.validation_id}
        )
    assert "validation" in payload(fetched), payload(fetched)
    assert payload(fetched)["validation"]["input_hash"] == output.validation.input_hash
    other_tenant = UUID("0190f000-0000-7000-8000-0000000000a2")
    async with open_client(mcp_server.base_url, issue_token(other_tenant)) as client:
        hidden = await client.call_tool_mcp(
            "get_validation_report", {"validation_id": output.validation.validation_id}
        )
    assert MCPErrorEnvelope.model_validate(payload(hidden)).error.code == "NOT_FOUND"

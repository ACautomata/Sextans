from __future__ import annotations

import asyncio
import threading
from uuid import UUID

import httpx
import pytest
from mcp.shared.exceptions import MCPError
from properties.application.properties.conformer import ConformerUnavailable
from properties.application.properties.publication import InMemoryPublicationRepository
from properties.config import Settings
from properties.main import PropertiesApplication
from properties.server import PropertiesToolbox
from sextans.common import InternalToken
from sextans.contracts import (
    ArtifactPayloadRules,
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


class BlockingConformerGenerator:
    """Holds the first conformer call until the test releases it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def generate(self, smiles: str) -> None:
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            self.release.wait(timeout=3.0)
        raise ConformerUnavailable("embedding_failed", "构象生成暂不可用")


class TestPropertiesToolHandlers:
    """Molecule properties MCP tool behavior."""

    def payload(self, result) -> dict:
        assert result.structured_content is not None, result.content
        return result.structured_content

    async def test_tools_list_exposes_property_tools(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = await client.list_tools()
        names = {tool.name for tool in tools}
        assert {"compute_properties", "rank_candidates"} <= names
        compute = next(tool for tool in tools if tool.name == "compute_properties")
        assert compute.description
        assert set(compute.input_schema["properties"]) == {
            "smiles",
            "properties",
            "include_conformer",
        }
        assert set(compute.input_schema["required"]) == {"smiles", "properties"}
        assert compute.input_schema["properties"]["include_conformer"]["type"] == "boolean"
        rank = next(tool for tool in tools if tool.name == "rank_candidates")
        assert set(rank.input_schema["properties"]) == {"candidates", "criteria"}
        assert set(rank.input_schema["required"]) == {"candidates", "criteria"}

    async def test_compute_properties_returns_structured_results_and_summary(
        self, mcp_server, issue_token, open_client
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
        parsed = ComputePropertiesOutput.model_validate(self.payload(result))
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
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            for args in (
                {"smiles": [], "properties": ["logp"]},
                {"smiles": ["CCO"], "properties": []},
                {"smiles": ["CCO"], "properties": ["unknown_property"]},
            ):
                result = await client.call_tool_mcp("compute_properties", args)
                assert result.is_error is False
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "INVALID_INPUT"
                assert envelope.error.retryable is False
                assert envelope.error.message

    async def test_compute_properties_is_deterministic_across_calls(
        self, mcp_server, issue_token, open_client
    ) -> None:
        args = {"smiles": ["O=S1(=O)CCCO1"], "properties": ["homo_ev", "lumo_ev", "logp"]}
        async with open_client(mcp_server.base_url, issue_token()) as client:
            first = self.payload(await client.call_tool_mcp("compute_properties", args))
            second = self.payload(await client.call_tool_mcp("compute_properties", args))
        assert first == second

    async def test_rank_candidates_returns_evidence_without_artifact_card(
        self, mcp_server, issue_token, open_client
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
        parsed = RankCandidatesOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert [item.molecule_id for item in parsed.ranked] == ["M-002", "M-001"]
        assert parsed.ranked[0].rationale
        assert parsed.artifact_card is None
        assert parsed.validation.status == "passed_with_warnings"
        assert parsed.validation.artifact_id is None
        assert parsed.ranked[0].molecule_id == "M-002"
        assert "M-002" in parsed.summary

    async def test_rank_candidates_no_results_is_not_an_error(
        self, mcp_server, issue_token, open_client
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
        parsed = RankCandidatesOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.ranked == []
        assert parsed.artifact_card is None
        assert len(parsed.excluded) == 2

    async def test_rank_candidates_invalid_input_returns_error_envelope(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            for args in (
                {"candidates": [], "criteria": {"weights": {"homo_ev": 1.0}}},
                {"candidates": CANDIDATES, "criteria": {"weights": {}}},
                {"candidates": CANDIDATES, "criteria": {"weights": {"nope": 1.0}}},
            ):
                result = await client.call_tool_mcp("rank_candidates", args)
                assert result.is_error is False
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "INVALID_INPUT"

    async def test_missing_or_invalid_token_is_rejected(
        self, mcp_server, issue_token, open_client
    ) -> None:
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

    async def test_health_and_ready_endpoints(self, mcp_server) -> None:
        async with httpx.AsyncClient(base_url=mcp_server.base_url) as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert ready.status_code == 200
        assert ready.json()["status"] == "ok"

    async def test_atomic_molecule_publication_is_idempotent_and_report_is_tenant_scoped(
        self, mcp_server, issue_token, open_client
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
        output = RankCandidatesOutput.model_validate(self.payload(first))
        assert output.validation.status == "passed_with_warnings"
        assert output.artifact_card.validation.artifact_id == str(output.artifact_card.artifact_id)
        assert (
            RankCandidatesOutput.model_validate(self.payload(repeated)).validation.validation_id
            == output.validation.validation_id
        )
        async with open_client(mcp_server.base_url, issue_token()) as client:
            fetched = await client.call_tool_mcp(
                "get_validation_report", {"validation_id": output.validation.validation_id}
            )
        authoritative = self.payload(fetched)["artifact_card"]
        assert authoritative["validation"]["input_hash"] == output.validation.input_hash
        assert authoritative == output.artifact_card.model_dump(mode="json")
        other_tenant = UUID("0190f000-0000-7000-8000-0000000000a2")
        async with open_client(mcp_server.base_url, issue_token(other_tenant)) as client:
            hidden = await client.call_tool_mcp(
                "get_validation_report", {"validation_id": output.validation.validation_id}
            )
        assert MCPErrorEnvelope.model_validate(self.payload(hidden)).error.code == "NOT_FOUND"

    async def test_published_molecule_card_payload_passes_shared_rules(
        self, mcp_server, issue_token, open_client
    ) -> None:
        args = {
            "candidates": [
                {"molecule_id": "M-1", "smiles": "CCO", "properties": {"molecular_weight": 1.0}}
            ],
            "criteria": {"weights": {"molecular_weight": 1.0}},
            "operation_id": "molecule-shared-rules",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            output = RankCandidatesOutput.model_validate(
                self.payload(await client.call_tool_mcp("publish_ranked_candidates", args))
            )
        assert output.artifact_card is not None
        ArtifactPayloadRules().validate("molecule_candidates", output.artifact_card.payload)

    async def test_out_of_range_criteria_returns_shared_structured_rejection(
        self, mcp_server, issue_token, open_client
    ) -> None:
        args = {
            "candidates": [
                {"molecule_id": "M-1", "smiles": "CCO", "properties": {"molecular_weight": 1.0}}
            ],
            "criteria": {"weights": {"molecular_weight": 1.0}, "top_k": 101},
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            ranked = await client.call_tool_mcp("rank_candidates", args)
            published = await client.call_tool_mcp(
                "publish_ranked_candidates",
                {**args, "operation_id": "molecule-over-range"},
            )
        for result in (ranked, published):
            assert result.is_error is False
            envelope = MCPErrorEnvelope.model_validate(self.payload(result))
            assert envelope.ok is False
            assert envelope.error.code == "INVALID_INPUT"
            assert envelope.error.retryable is False
            assert envelope.error.message == "top_k must be <= 100"
            assert "Traceback" not in envelope.error.message
            assert envelope.error.details["artifact_type"] == "molecule_candidates"
            assert envelope.error.details["violations"][0]["path"] == "criteria.top_k"
            assert envelope.error.details["violations"][0]["rule"] == "maximum"

    async def test_publication_persists_failed_and_indeterminate_exploration_cards(
        self, mcp_server, issue_token, open_client
    ) -> None:
        invalid_args = {
            "candidates": [{"molecule_id": "bad", "smiles": "not-a-smiles", "properties": {}}],
            "criteria": {"weights": {"molecular_weight": 1.0}},
            "operation_id": "molecule-invalid-structure",
        }
        missing_args = {
            "candidates": [{"molecule_id": "external-only", "properties": {}}],
            "criteria": {"weights": {"molecular_weight": 1.0}},
            "operation_id": "molecule-missing-property",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            invalid = RankCandidatesOutput.model_validate(
                self.payload(await client.call_tool_mcp("publish_ranked_candidates", invalid_args))
            )
            missing = RankCandidatesOutput.model_validate(
                self.payload(await client.call_tool_mcp("publish_ranked_candidates", missing_args))
            )
            invalid_read = await client.call_tool_mcp(
                "get_validation_report", {"validation_id": invalid.validation.validation_id}
            )
        assert invalid.validation.status == "failed"
        assert invalid.validation.violations[0].code == "invalid_molecular_structure"
        assert invalid.artifact_card is not None
        assert invalid.artifact_card.artifact_id is None
        assert invalid.artifact_card.validation_state == "failed"
        assert missing.validation.status == "indeterminate"
        assert missing.validation.indeterminate[0].code == "property_indeterminate"
        assert missing.artifact_card is not None
        assert missing.artifact_card.validation_state == "indeterminate"
        raw = self.payload(invalid_read)["artifact_card"]
        assert raw["validation"] == invalid.validation.model_dump(mode="json")
        assert raw["validation_state"] == "failed"
        assert raw["artifact_id"] is None

    async def test_ranking_marks_computed_and_external_property_provenance(
        self, mcp_server, issue_token, open_client
    ) -> None:
        args = {
            "candidates": [
                {
                    "molecule_id": "computed",
                    "smiles": "CCO",
                    "properties": {"molecular_weight": 1.0},
                },
                {"molecule_id": "external", "properties": {"molecular_weight": 60.0}},
            ],
            "criteria": {"weights": {"molecular_weight": 1.0}},
            "operation_id": "molecule-property-provenance",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            output = RankCandidatesOutput.model_validate(
                self.payload(await client.call_tool_mcp("publish_ranked_candidates", args))
            )
        by_id = {item.molecule_id: item for item in output.ranked}
        computed = by_id["computed"].property_sources["molecular_weight"]
        external = by_id["external"].property_sources["molecular_weight"]
        assert computed.source == "computed"
        assert computed.implementation_version == output.validation.implementation_version
        assert external.source == "external"
        assert external.implementation_version is None
        assert output.validation.warnings[0].code == "self_reported_property_conflict"

    async def test_postgres_rejects_operation_reuse_viewer_and_concurrent_duplicate(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        args = {
            "candidates": [{"molecule_id": "M-1", "smiles": "CCO", "properties": {}}],
            "criteria": {"weights": {"molecular_weight": 1.0}},
            "operation_id": "molecule-reused-operation",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            first, repeated = await asyncio.gather(
                client.call_tool_mcp("publish_ranked_candidates", args),
                client.call_tool_mcp("publish_ranked_candidates", args),
            )
            reused = await client.call_tool_mcp(
                "publish_ranked_candidates",
                {
                    **args,
                    "candidates": [{"molecule_id": "M-2", "smiles": "CCCO", "properties": {}}],
                },
            )
        first_id = RankCandidatesOutput.model_validate(
            self.payload(first)
        ).artifact_card.artifact_id
        second_id = RankCandidatesOutput.model_validate(
            self.payload(repeated)
        ).artifact_card.artifact_id
        assert first_id == second_id
        assert MCPErrorEnvelope.model_validate(self.payload(reused)).error.code == "INVALID_INPUT"
        viewer_token = InternalToken.issue(
            secret="test-internal-jwt-secret-for-molecule-properties",
            tenant_id="0190f000-0000-7000-8000-0000000000a1",
            user_id="0190f000-0000-7000-8000-0000000000b1",
            request_id="viewer-127",
            scope="mcp:properties",
            role="viewer",
        )
        async with open_client(mcp_server.base_url, viewer_token) as client:
            denied = await client.call_tool_mcp("publish_ranked_candidates", args)
        assert MCPErrorEnvelope.model_validate(self.payload(denied)).error.code == "FORBIDDEN"

    async def test_compute_properties_conformer_is_deterministic_and_structured(
        self, mcp_server, issue_token, open_client
    ) -> None:
        args = {
            "smiles": ["CCO", "c1ccccc1", "not-a-smiles"],
            "properties": ["molecular_weight"],
            "include_conformer": True,
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            first = self.payload(await client.call_tool_mcp("compute_properties", args))
            second = self.payload(await client.call_tool_mcp("compute_properties", args))
        assert first == second
        parsed = ComputePropertiesOutput.model_validate(first)
        assert parsed.valid_count == 2
        assert parsed.invalid_count == 1
        ethanol = parsed.results[0]
        assert ethanol.conformer is not None
        assert ethanol.conformer_error is None
        assert ethanol.conformer.method.startswith("rdkit-etkdg-v3")
        assert len(ethanol.conformer.atoms) == 9
        assert all(
            isinstance(atom.x, float) and isinstance(atom.y, float) and isinstance(atom.z, float)
            for atom in ethanol.conformer.atoms
        )
        assert len(parsed.results[1].conformer.atoms) == 12
        invalid = parsed.results[2]
        assert invalid.valid is False
        assert invalid.error
        assert invalid.error_code == "invalid_smiles"
        assert invalid.conformer is None
        assert invalid.conformer_error is None

    async def test_large_conformer_batch_does_not_block_health_requests(self) -> None:
        generator = BlockingConformerGenerator()
        settings = Settings(
            internal_jwt_secret="test-internal-jwt-secret-for-molecule-properties",
            required_scope="mcp:properties",
        )
        app = PropertiesApplication(
            settings,
            repository=InMemoryPublicationRepository(),
            conformer_generator=generator,
        ).app
        toolbox = PropertiesToolbox(conformer_generator=generator)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            batch = asyncio.create_task(
                toolbox.compute_properties(["CCO"] * 200, ["molecular_weight"], True)
            )
            try:
                started = await asyncio.to_thread(generator.started.wait, 1.0)
                assert started is True
                response = await asyncio.wait_for(client.get("/healthz"), timeout=0.5)
                assert response.status_code == 200
                assert response.json() == {"status": "ok"}
                assert generator.release.is_set() is False
            finally:
                generator.release.set()
            result = await asyncio.wait_for(batch, timeout=5.0)
        assert result["data"]["ok"] is True
        assert result["data"]["valid_count"] == 200

    async def test_compute_properties_without_conformer_flag_omits_coordinates(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "compute_properties",
                {"smiles": ["CCO"], "properties": ["molecular_weight"]},
            )
        parsed = ComputePropertiesOutput.model_validate(self.payload(result))
        assert parsed.results[0].conformer is None
        assert parsed.results[0].conformer_error is None

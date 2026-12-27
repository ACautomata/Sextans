from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from formulation.application.formulation.seed import SeedFormulation
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from sextans.common import InternalToken
from sextans.contracts import (
    ArtifactPayloadRules,
    FindSimilarFormulationsOutput,
    MCPErrorEnvelope,
    ValidateAndPublishFormulationOutput,
    ValidateFormulationOutput,
    ValidationReport,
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


class TestFormulationToolHandlers:
    """Formulation rules MCP tool behavior."""

    async def seed(self, repository, tenant_id: UUID = TENANT_A) -> None:
        await SeedFormulation(repository).execute(
            tenant_id, SEED_DIR / "rules.json", SEED_DIR / "formulations.json"
        )

    def payload(self, result) -> dict:
        assert result.structured_content is not None, result.content
        return result.structured_content

    async def test_tools_list_exposes_formulation_rules_tools(
        self, mcp_server, issue_token, open_client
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
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "validate_formulation",
                {
                    "components": VALID_COMPONENTS,
                    "process_params": {
                        "temperature_c": 45,
                        "water_content_ppm": 12,
                        "flash_point_c": 30,
                    },
                    "name": "高镍三元电解液候选配方 A",
                },
            )
        assert result.is_error is False
        parsed = ValidateFormulationOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.passed is True
        assert parsed.report.rules_checked == 10
        assert parsed.report.errors == 0
        assert parsed.report.warnings == 0
        assert parsed.artifact_card is None
        assert parsed.validation is not None
        assert parsed.validation.status == "passed"
        assert parsed.validation.artifact_id is None
        assert parsed.validation.input["name"] == "高镍三元电解液候选配方 A"
        assert parsed.validation.input_hash.startswith("sha256:")
        assert {finding["category"] for finding in parsed.validation.findings} >= {
            "compatibility",
            "safety",
            "cost",
            "regulatory",
        }
        assert "不是发布凭证" in parsed.summary

    async def test_validate_formulation_failure_returns_report_without_artifact_card(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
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
        parsed = ValidateFormulationOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.passed is False
        assert parsed.artifact_card is None
        failed = {finding.rule_key for finding in parsed.report.findings if not finding.passed}
        assert "ratio.sum" in failed
        assert "compatibility.pc_limit" in failed
        assert "regulatory.forbidden_substance" in failed
        assert "safety.water_content_max" in failed
        assert parsed.validation.status == "failed"
        assert parsed.validation.violations
        assert parsed.validation.violations[0].input_ref
        assert parsed.validation.scope.covered
        assert "未通过" in parsed.summary

    async def test_validate_formulation_invalid_input_returns_error_envelope(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            for args in (
                {"components": []},
                {"components": [{"name": "碳酸乙烯酯", "ratio": 2.0}]},
                {"components": [{"name": "碳酸乙烯酯", "ratio": 1.0}], "name": "   "},
                {"components": [{"name": "", "ratio": 1.0}]},
            ):
                result = await client.call_tool_mcp("validate_formulation", args)
                assert result.is_error is False
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "INVALID_INPUT"
                assert envelope.error.retryable is False
                assert envelope.error.message

    async def test_find_similar_formulations_ranks_matches(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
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
        parsed = FindSimilarFormulationsOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.total >= 1
        assert parsed.items[0].name == "高镍三元电解液基准配方"
        assert parsed.items[0].similarity == pytest.approx(1.0)
        assert "共享 4 个组分" in parsed.items[0].match_reason
        assert parsed.items[0].components[0].name == "碳酸乙烯酯"
        assert parsed.items[0].process_params["temperature_c"] == 45
        assert "相似配方" in parsed.summary

    async def test_find_similar_formulations_no_results_is_not_an_error(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "find_similar_formulations",
                {
                    "spec": {
                        "components": [{"name": "不存在的组分", "role": "solvent", "ratio": 1.0}]
                    }
                },
            )
        parsed = FindSimilarFormulationsOutput.model_validate(self.payload(result))
        assert parsed.ok is True
        assert parsed.items == []
        assert parsed.total == 0
        assert "未找到" in parsed.summary

    async def test_find_similar_formulations_invalid_spec_returns_error_envelope(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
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
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "INVALID_INPUT"

    async def test_tenant_isolation_uses_jwt_tenant(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository, TENANT_A)
        async with open_client(mcp_server.base_url, issue_token(TENANT_B)) as client:
            similar = await client.call_tool_mcp(
                "find_similar_formulations",
                {"spec": {"components": VALID_COMPONENTS}},
            )
            validated = await client.call_tool_mcp(
                "validate_formulation",
                {"components": VALID_COMPONENTS, "process_params": {"water_content_ppm": 12}},
            )
        parsed_similar = FindSimilarFormulationsOutput.model_validate(self.payload(similar))
        assert parsed_similar.ok is True
        assert parsed_similar.items == []
        parsed_validate = ValidateFormulationOutput.model_validate(self.payload(validated))
        assert parsed_validate.report.rules_checked == 0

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

    async def test_health_and_ready_endpoints(self, mcp_server) -> None:
        async with httpx.AsyncClient(base_url=mcp_server.base_url) as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert ready.status_code == 200
        assert ready.json()["checks"]["postgres"] == "ok"

    async def test_validate_and_publish_atomically_persists_one_idempotent_verified_artifact(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        args = {
            "components": VALID_COMPONENTS,
            "process_params": {"water_content_ppm": 12, "flash_point_c": 30},
            "name": "高镍三元电解液候选配方 A",
            "operation_id": "task-127-formulation-1",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp("validate_and_publish_formulation", args)
            repeated = await client.call_tool_mcp("validate_and_publish_formulation", args)
        assert result.is_error is False
        first = ValidateAndPublishFormulationOutput.model_validate(self.payload(result))
        second = ValidateAndPublishFormulationOutput.model_validate(self.payload(repeated))
        assert first.validation.status == "passed"
        assert first.artifact_card is not None
        assert str(first.artifact_card.artifact_id) == first.validation.artifact_id
        assert second.artifact_card.artifact_id == first.artifact_card.artifact_id
        assert second.operation_id == first.operation_id
        assert await repository.count_publications(TENANT_A) == 1

    async def test_published_formulation_card_payload_passes_shared_rules(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp(
                "validate_and_publish_formulation",
                {
                    "components": VALID_COMPONENTS,
                    "process_params": {"water_content_ppm": 12, "flash_point_c": 30},
                    "name": "高镍三元电解液候选配方 A",
                    "operation_id": "task-127-shared-rules",
                },
            )
        output = ValidateAndPublishFormulationOutput.model_validate(self.payload(result))
        assert output.artifact_card is not None
        ArtifactPayloadRules().validate(
            "formulation_candidates", output.artifact_card.payload
        )

    async def test_out_of_range_ratio_returns_shared_structured_rejection(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        components = [
            {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 1.5},
            {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.2},
        ]
        async with open_client(mcp_server.base_url, issue_token()) as client:
            validated = await client.call_tool_mcp(
                "validate_formulation", {"components": components}
            )
            published = await client.call_tool_mcp(
                "validate_and_publish_formulation",
                {"components": components, "operation_id": "task-127-over-range"},
            )
            similar = await client.call_tool_mcp(
                "find_similar_formulations", {"spec": {"components": components}}
            )
        for result in (validated, published, similar):
            assert result.is_error is False
            envelope = MCPErrorEnvelope.model_validate(self.payload(result))
            assert envelope.ok is False
            assert envelope.error.code == "INVALID_INPUT"
            assert envelope.error.retryable is False
            assert envelope.error.message == "ratio must be <= 1"
            assert "Traceback" not in envelope.error.message
            assert envelope.error.details["violations"][0]["path"] == "components[0].ratio"
            assert envelope.error.details["violations"][0]["rule"] == "maximum"

    async def test_validate_and_publish_rejects_invalid_and_uncovered_proposals(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        async with open_client(mcp_server.base_url, issue_token()) as client:
            invalid = await client.call_tool_mcp(
                "validate_and_publish_formulation",
                {
                    "components": [
                        {"name": "碳酸丙烯酯", "role": "solvent", "ratio": 0.50},
                        {"name": "全氟辛酸", "role": "additive", "ratio": 0.10},
                    ],
                    "process_params": {"water_content_ppm": 50},
                    "operation_id": "task-127-invalid",
                },
            )
        async with open_client(mcp_server.base_url, issue_token(TENANT_B)) as client:
            uncovered = await client.call_tool_mcp(
                "validate_and_publish_formulation",
                {"components": VALID_COMPONENTS, "operation_id": "tenant-b-empty"},
            )
        failed = ValidateAndPublishFormulationOutput.model_validate(self.payload(invalid))
        assert failed.validation.status == "failed"
        assert failed.artifact_card is not None
        assert failed.artifact_card.artifact_id is None
        assert failed.artifact_card.validation_state == "failed"
        assert failed.validation.violations
        finding = failed.validation.violations[0]
        assert finding.input_ref.startswith("components")
        assert failed.validation.scope.covered
        assert failed.validation.rule_set_version
        assert failed.validation.input_hash
        empty = ValidateAndPublishFormulationOutput.model_validate(self.payload(uncovered))
        assert empty.validation.status == "indeterminate"
        assert empty.validation.passed is False
        assert any(issue.code == "no_applicable_rules" for issue in empty.validation.indeterminate)
        assert empty.validation.scope.covered == []
        assert empty.artifact_card is not None
        assert empty.artifact_card.artifact_id is None
        assert empty.artifact_card.validation_state == "indeterminate"
        assert await repository.count_publications(TENANT_A) == 0

    async def test_publication_rejects_reused_key_viewer_and_cross_tenant_report(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        args = {
            "components": VALID_COMPONENTS,
            "process_params": {"water_content_ppm": 12, "flash_point_c": 30},
            "operation_id": "task-127-idempotency",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            published = await client.call_tool_mcp("validate_and_publish_formulation", args)
            reused = await client.call_tool_mcp(
                "validate_and_publish_formulation",
                {**args, "process_params": {"water_content_ppm": 18, "flash_point_c": 30}},
            )
        report = ValidateAndPublishFormulationOutput.model_validate(
            self.payload(published)
        ).validation
        envelope = MCPErrorEnvelope.model_validate(self.payload(reused))
        assert envelope.error.code == "INVALID_INPUT"
        assert envelope.error.details["category"] == "idempotency_conflict"
        assert await repository.count_publications(TENANT_A) == 1
        viewer_token = InternalToken.issue(
            secret="test-internal-jwt-secret-for-formulation-rules",
            tenant_id=str(TENANT_A),
            user_id="0190f000-0000-7000-8000-0000000000b1",
            request_id="req-viewer",
            scope="mcp:formulation",
            role="viewer",
        )
        async with open_client(mcp_server.base_url, viewer_token) as client:
            denied = await client.call_tool_mcp("validate_and_publish_formulation", args)
        assert MCPErrorEnvelope.model_validate(self.payload(denied)).error.code == "FORBIDDEN"
        async with open_client(mcp_server.base_url, issue_token(TENANT_B)) as client:
            hidden = await client.call_tool_mcp(
                "get_validation_report", {"validation_id": report.validation_id}
            )
        assert MCPErrorEnvelope.model_validate(self.payload(hidden)).error.code == "NOT_FOUND"
        async with open_client(mcp_server.base_url, issue_token()) as client:
            fetched = await client.call_tool_mcp(
                "get_validation_report", {"validation_id": report.validation_id}
            )
        assert (
            self.payload(fetched)["artifact_card"]["validation"]["input_hash"] == report.input_hash
        )
        assert await repository.count_publications(TENANT_A) == 1

    def test_public_validation_contract_rejects_spoofed_pass_flag(self) -> None:
        report = {
            "validation_id": "0190f000-0000-7000-8000-0000000000e1",
            "domain": "formulation_candidates",
            "status": "failed",
            "passed": True,
            "scope": {"domain": "配方"},
            "input": {},
            "input_hash": "sha256:" + "0" * 64,
            "rule_set_version": "rules-v1",
            "implementation_version": "impl-v1",
        }
        with pytest.raises(ValidationError):
            ValidationReport.model_validate(report)

    async def test_postgres_concurrent_formulation_replay_returns_one_result(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        args = {
            "components": VALID_COMPONENTS,
            "process_params": {"water_content_ppm": 12, "flash_point_c": 30},
            "operation_id": "formulation-concurrent-127",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            first, second = await asyncio.gather(
                client.call_tool_mcp("validate_and_publish_formulation", args),
                client.call_tool_mcp("validate_and_publish_formulation", args),
            )
        left = ValidateAndPublishFormulationOutput.model_validate(self.payload(first))
        right = ValidateAndPublishFormulationOutput.model_validate(self.payload(second))
        assert left.artifact_card.artifact_id == right.artifact_card.artifact_id
        assert await repository.count_publications(TENANT_A) == 1

    async def test_validate_and_publish_missing_optional_rule_input_is_indeterminate(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        args = {
            "components": VALID_COMPONENTS,
            "process_params": {"water_content_ppm": 12},
            "name": "缺少闪点的候选配方",
            "operation_id": "task-127-missing-optional",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp("validate_and_publish_formulation", args)
            validated = await client.call_tool_mcp(
                "validate_formulation",
                {
                    "components": VALID_COMPONENTS,
                    "process_params": {"water_content_ppm": 12},
                    "name": "缺少闪点的候选配方",
                },
            )
        published = ValidateAndPublishFormulationOutput.model_validate(self.payload(result))
        assert published.validation.status == "indeterminate"
        assert published.validation.passed is False
        assert published.artifact_card is not None
        assert published.artifact_card.artifact_id is None
        assert published.artifact_card.validation_state == "indeterminate"
        assert "未发布已核验候选" in published.summary
        issue = next(
            item
            for item in published.validation.indeterminate
            if item.rule_key == "safety.flash_point_min"
        )
        assert issue.code == "rule_not_applicable"
        assert "safety.flash_point_min" not in published.validation.scope.covered
        assert await repository.count_publications(TENANT_A) == 0

        standalone = ValidateFormulationOutput.model_validate(self.payload(validated))
        assert standalone.passed is False
        assert standalone.validation is not None
        assert standalone.validation.status == "indeterminate"
        assert standalone.report.passed is False
        assert standalone.report.rules_checked == 9
        assert "safety.flash_point_min" not in standalone.validation.scope.covered

    async def test_validate_and_publish_missing_required_rule_input_is_indeterminate(
        self, mcp_server, repository, issue_token, open_client
    ) -> None:
        await self.seed(repository)
        args = {
            "components": VALID_COMPONENTS,
            "process_params": {"flash_point_c": 30},
            "name": "缺少水分的候选配方",
            "operation_id": "task-127-missing-required",
        }
        async with open_client(mcp_server.base_url, issue_token()) as client:
            result = await client.call_tool_mcp("validate_and_publish_formulation", args)
        published = ValidateAndPublishFormulationOutput.model_validate(self.payload(result))
        assert published.validation.status == "indeterminate"
        assert published.artifact_card is not None
        assert published.artifact_card.artifact_id is None
        issue = next(
            item
            for item in published.validation.indeterminate
            if item.rule_key == "safety.water_content_max"
        )
        assert issue.code == "required_input_missing"
        assert "safety.water_content_max" not in published.validation.scope.covered
        assert not published.validation.violations
        assert await repository.count_publications(TENANT_A) == 0

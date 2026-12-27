from __future__ import annotations

from datetime import UTC, datetime, timedelta

from runtime.app.review.model import ReviewContext, ReviewRequest
from runtime.app.review.rules import (
    ArgumentSchemaRule,
    CallRateRule,
    CapabilityWhitelistRule,
    DataScopeRule,
    DeterministicReviewRules,
    SensitiveFieldRule,
)
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.registry import SkillDefinition, SkillRegistry

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class TestReviewRules:
    def make_context(self, **overrides) -> ReviewContext:
        defaults = {
            "tenant_id": "tenant-a",
            "user_id": "user-1",
            "session_id": "session-1",
            "active_skills": ("molecule_screening",),
            "review_mode": "auto",
            "now": NOW,
        }
        defaults.update(overrides)
        return ReviewContext(**defaults)

    def make_request(
        self, tool_name: str = "search_compounds", args: dict | None = None
    ) -> ReviewRequest:
        return ReviewRequest(
            tool_call_id="call-1",
            tool_name=tool_name,
            args=args if args is not None else {"query": "成膜添加剂", "top_k": 5},
        )

    def make_skills(self) -> SkillRegistry:
        return SkillRegistry(
            [
                SkillDefinition(
                    id="molecule_screening",
                    name="分子筛查",
                    description="筛选候选分子",
                    instructions="...",
                    bound_tools=("search_compounds", "compute_properties", "search_knowledge"),
                ),
                SkillDefinition(
                    id="literature_search",
                    name="文献检索",
                    description="检索文献",
                    instructions="...",
                    bound_tools=("search_knowledge", "fetch_passage"),
                ),
            ]
        )

    def make_catalog(self) -> ToolCatalog:
        return ToolCatalog(
            [
                ToolDefinition(
                    name="search_compounds",
                    mcp_server="compound",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "minLength": 1},
                            "top_k": {"type": "integer", "minimum": 1, "maximum": 100},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="compute_properties",
                    mcp_server="properties",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "smiles": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                            "properties": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["smiles", "properties"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="search_knowledge",
                    mcp_server="knowledge",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "minLength": 1},
                            "corpus_ids": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                ),
            ]
        )

    def test_capability_whitelist_allows_bound_tool(self) -> None:
        rule = CapabilityWhitelistRule(self.make_skills())
        assert rule.check(self.make_request(), self.make_context()) is None

    def test_capability_whitelist_denies_tool_outside_active_skills(self) -> None:
        rule = CapabilityWhitelistRule(self.make_skills())
        violation = rule.check(
            self.make_request("compute_properties", {"smiles": ["C"], "properties": ["mw"]}),
            self.make_context(active_skills=("literature_search",)),
        )
        assert violation is not None
        assert violation.rule == "capability_whitelist"
        assert violation.code == "TOOL_NOT_IN_ACTIVE_CAPABILITY"

    def test_capability_whitelist_denies_when_no_skill_active(self) -> None:
        rule = CapabilityWhitelistRule(self.make_skills())
        violation = rule.check(self.make_request(), self.make_context(active_skills=()))
        assert violation is not None
        assert violation.code == "NO_ACTIVE_CAPABILITY"

    def test_argument_schema_accepts_valid_args(self) -> None:
        rule = ArgumentSchemaRule(self.make_catalog())
        assert rule.check(self.make_request(), self.make_context()) is None

    def test_argument_schema_rejects_missing_required_and_wrong_type(self) -> None:
        rule = ArgumentSchemaRule(self.make_catalog())
        missing = rule.check(self.make_request("search_compounds", {}), self.make_context())
        assert missing is not None
        assert missing.rule == "argument_schema"
        assert missing.code == "INVALID_ARGUMENTS"

        wrong_type = rule.check(
            self.make_request("search_compounds", {"query": "x", "top_k": "many"}),
            self.make_context(),
        )
        assert wrong_type is not None
        assert wrong_type.code == "INVALID_ARGUMENTS"

    def test_argument_schema_rejects_unknown_tool(self) -> None:
        rule = ArgumentSchemaRule(self.make_catalog())
        violation = rule.check(self.make_request("mystery_tool", {}), self.make_context())
        assert violation is not None
        assert violation.code == "UNKNOWN_TOOL"

    def test_data_scope_allows_same_tenant_and_known_corpus(self) -> None:
        rule = DataScopeRule()
        request = self.make_request(
            "search_knowledge",
            {"query": "电解液", "corpus_ids": ["corpus-1"], "tenant_id": "tenant-a"},
        )
        context = self.make_context(allowed_corpus_ids=frozenset({"corpus-1", "corpus-2"}))
        assert rule.check(request, context) is None

    def test_data_scope_denies_other_tenant(self) -> None:
        rule = DataScopeRule()
        request = self.make_request("search_knowledge", {"query": "x", "tenant_id": "tenant-b"})
        violation = rule.check(request, self.make_context())
        assert violation is not None
        assert violation.rule == "data_scope"
        assert violation.code == "TENANT_SCOPE_VIOLATION"

    def test_data_scope_denies_nested_tenant_reference(self) -> None:
        rule = DataScopeRule()
        request = self.make_request(
            "search_knowledge", {"query": "x", "filters": {"target_tenant_id": "tenant-b"}}
        )
        violation = rule.check(request, self.make_context())
        assert violation is not None
        assert violation.code == "TENANT_SCOPE_VIOLATION"

    def test_data_scope_denies_unknown_data_scope_and_corpus(self) -> None:
        rule = DataScopeRule()
        scope = rule.check(
            self.make_request("search_knowledge", {"query": "x", "data_scope": "cross_tenant"}),
            self.make_context(),
        )
        assert scope is not None
        assert scope.code == "DATA_SCOPE_VIOLATION"

        corpus = rule.check(
            self.make_request("search_knowledge", {"query": "x", "corpus_ids": ["corpus-9"]}),
            self.make_context(allowed_corpus_ids=frozenset({"corpus-1"})),
        )
        assert corpus is not None
        assert corpus.code == "DATA_SCOPE_VIOLATION"

    def test_sensitive_field_detects_keys_values_and_nested_fields(self) -> None:
        rule = SensitiveFieldRule()
        for args in (
            {"query": "x", "password": "p"},
            {"query": "x", "filters": {"api_key": "k"}},
            {"query": "Bearer abcdef"},
            {"query": "-----BEGIN RSA PRIVATE KEY-----"},
        ):
            violation = rule.check(self.make_request("search_knowledge", args), self.make_context())
            assert violation is not None, args
            assert violation.rule == "sensitive_field"
            assert violation.code == "SENSITIVE_FIELD_DETECTED"

    def test_sensitive_field_allows_normal_args(self) -> None:
        rule = SensitiveFieldRule()
        assert rule.check(self.make_request(), self.make_context()) is None

    def test_call_rate_denies_when_window_is_full(self) -> None:
        rule = CallRateRule()
        recent = tuple(NOW - timedelta(seconds=i) for i in range(3))
        violation = rule.check(
            self.make_request(),
            self.make_context(recent_call_times=recent, max_calls_per_window=3, window_seconds=60),
        )
        assert violation is not None
        assert violation.rule == "call_rate"
        assert violation.code == "RATE_LIMIT_EXCEEDED"
        assert violation.retryable is True

    def test_call_rate_ignores_calls_outside_window(self) -> None:
        rule = CallRateRule()
        old = tuple(NOW - timedelta(seconds=120 + i) for i in range(5))
        assert (
            rule.check(
                self.make_request(),
                self.make_context(recent_call_times=old, max_calls_per_window=3, window_seconds=60),
            )
            is None
        )

    def test_deterministic_rules_collect_all_violations(self) -> None:
        rules = DeterministicReviewRules.default(
            self.make_skills(), self.make_catalog(), max_calls_per_window=30, window_seconds=60
        )
        evaluation = rules.evaluate(
            self.make_request(
                "compute_properties", {"smiles": [], "properties": ["mw"], "password": "p"}
            ),
            self.make_context(active_skills=("literature_search",)),
        )
        assert not evaluation.allowed
        codes = {v.code for v in evaluation.violations}
        expected = {
            "TOOL_NOT_IN_ACTIVE_CAPABILITY",
            "INVALID_ARGUMENTS",
            "SENSITIVE_FIELD_DETECTED",
        }
        assert expected <= codes

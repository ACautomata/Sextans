from __future__ import annotations

from datetime import UTC, datetime, timedelta

from runtime_app.review.model import ReviewContext, ReviewRequest
from runtime_app.review.rules import (
    ArgumentSchemaRule,
    CallRateRule,
    CapabilityWhitelistRule,
    DataScopeRule,
    DeterministicReviewRules,
    SensitiveFieldRule,
)
from runtime_app.skills.catalog import ToolCatalog, ToolDefinition
from runtime_app.skills.registry import SkillDefinition, SkillRegistry

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_context(**overrides) -> ReviewContext:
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


def make_request(tool_name: str = "search_compounds", args: dict | None = None) -> ReviewRequest:
    return ReviewRequest(
        tool_call_id="call-1",
        tool_name=tool_name,
        args=args if args is not None else {"query": "成膜添加剂", "top_k": 5},
    )


def make_skills() -> SkillRegistry:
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


def make_catalog() -> ToolCatalog:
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


def test_capability_whitelist_allows_bound_tool() -> None:
    rule = CapabilityWhitelistRule(make_skills())
    assert rule.check(make_request(), make_context()) is None


def test_capability_whitelist_denies_tool_outside_active_skills() -> None:
    rule = CapabilityWhitelistRule(make_skills())
    violation = rule.check(
        make_request("compute_properties", {"smiles": ["C"], "properties": ["mw"]}),
        make_context(active_skills=("literature_search",)),
    )
    assert violation is not None
    assert violation.rule == "capability_whitelist"
    assert violation.code == "TOOL_NOT_IN_ACTIVE_CAPABILITY"


def test_capability_whitelist_denies_when_no_skill_active() -> None:
    rule = CapabilityWhitelistRule(make_skills())
    violation = rule.check(make_request(), make_context(active_skills=()))
    assert violation is not None
    assert violation.code == "NO_ACTIVE_CAPABILITY"


def test_argument_schema_accepts_valid_args() -> None:
    rule = ArgumentSchemaRule(make_catalog())
    assert rule.check(make_request(), make_context()) is None


def test_argument_schema_rejects_missing_required_and_wrong_type() -> None:
    rule = ArgumentSchemaRule(make_catalog())
    missing = rule.check(make_request("search_compounds", {}), make_context())
    assert missing is not None
    assert missing.rule == "argument_schema"
    assert missing.code == "INVALID_ARGUMENTS"

    wrong_type = rule.check(
        make_request("search_compounds", {"query": "x", "top_k": "many"}), make_context()
    )
    assert wrong_type is not None
    assert wrong_type.code == "INVALID_ARGUMENTS"


def test_argument_schema_rejects_unknown_tool() -> None:
    rule = ArgumentSchemaRule(make_catalog())
    violation = rule.check(make_request("mystery_tool", {}), make_context())
    assert violation is not None
    assert violation.code == "UNKNOWN_TOOL"


def test_data_scope_allows_same_tenant_and_known_corpus() -> None:
    rule = DataScopeRule()
    request = make_request(
        "search_knowledge", {"query": "电解液", "corpus_ids": ["corpus-1"], "tenant_id": "tenant-a"}
    )
    context = make_context(allowed_corpus_ids=frozenset({"corpus-1", "corpus-2"}))
    assert rule.check(request, context) is None


def test_data_scope_denies_other_tenant() -> None:
    rule = DataScopeRule()
    request = make_request("search_knowledge", {"query": "x", "tenant_id": "tenant-b"})
    violation = rule.check(request, make_context())
    assert violation is not None
    assert violation.rule == "data_scope"
    assert violation.code == "TENANT_SCOPE_VIOLATION"


def test_data_scope_denies_nested_tenant_reference() -> None:
    rule = DataScopeRule()
    request = make_request(
        "search_knowledge", {"query": "x", "filters": {"target_tenant_id": "tenant-b"}}
    )
    violation = rule.check(request, make_context())
    assert violation is not None
    assert violation.code == "TENANT_SCOPE_VIOLATION"


def test_data_scope_denies_unknown_data_scope_and_corpus() -> None:
    rule = DataScopeRule()
    scope = rule.check(
        make_request("search_knowledge", {"query": "x", "data_scope": "cross_tenant"}),
        make_context(),
    )
    assert scope is not None
    assert scope.code == "DATA_SCOPE_VIOLATION"

    corpus = rule.check(
        make_request("search_knowledge", {"query": "x", "corpus_ids": ["corpus-9"]}),
        make_context(allowed_corpus_ids=frozenset({"corpus-1"})),
    )
    assert corpus is not None
    assert corpus.code == "DATA_SCOPE_VIOLATION"


def test_sensitive_field_detects_keys_values_and_nested_fields() -> None:
    rule = SensitiveFieldRule()
    for args in (
        {"query": "x", "password": "p"},
        {"query": "x", "filters": {"api_key": "k"}},
        {"query": "Bearer abcdef"},
        {"query": "-----BEGIN RSA PRIVATE KEY-----"},
    ):
        violation = rule.check(make_request("search_knowledge", args), make_context())
        assert violation is not None, args
        assert violation.rule == "sensitive_field"
        assert violation.code == "SENSITIVE_FIELD_DETECTED"


def test_sensitive_field_allows_normal_args() -> None:
    rule = SensitiveFieldRule()
    assert rule.check(make_request(), make_context()) is None


def test_call_rate_denies_when_window_is_full() -> None:
    rule = CallRateRule()
    recent = tuple(NOW - timedelta(seconds=i) for i in range(3))
    violation = rule.check(
        make_request(),
        make_context(recent_call_times=recent, max_calls_per_window=3, window_seconds=60),
    )
    assert violation is not None
    assert violation.rule == "call_rate"
    assert violation.code == "RATE_LIMIT_EXCEEDED"
    assert violation.retryable is True


def test_call_rate_ignores_calls_outside_window() -> None:
    rule = CallRateRule()
    old = tuple(NOW - timedelta(seconds=120 + i) for i in range(5))
    assert (
        rule.check(
            make_request(),
            make_context(recent_call_times=old, max_calls_per_window=3, window_seconds=60),
        )
        is None
    )


def test_deterministic_rules_collect_all_violations() -> None:
    rules = DeterministicReviewRules.default(
        make_skills(), make_catalog(), max_calls_per_window=30, window_seconds=60
    )
    evaluation = rules.evaluate(
        make_request("compute_properties", {"smiles": [], "properties": ["mw"], "password": "p"}),
        make_context(active_skills=("literature_search",)),
    )
    assert not evaluation.allowed
    codes = {v.code for v in evaluation.violations}
    expected = {"TOOL_NOT_IN_ACTIVE_CAPABILITY", "INVALID_ARGUMENTS", "SENSITIVE_FIELD_DETECTED"}
    assert expected <= codes

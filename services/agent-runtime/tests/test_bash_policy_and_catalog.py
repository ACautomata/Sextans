from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import yaml
from runtime.app.review.model import (
    ClassifierVerdict,
    ReviewContext,
    ReviewRequest,
)
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import (
    ArgumentSchemaRule,
    BashCommandPolicyRule,
    CapabilityWhitelistRule,
    DeterministicReviewRules,
    SensitiveFieldRule,
)
from runtime.app.skills.activation import BUILTIN_TOOL_NAMES, SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SKILLS_DIRECTORY, SkillRegistry
from sextans.contracts import ReviewDecision


class SpyClassifier:
    def __init__(self) -> None:
        self.calls = 0

    async def classify(self, request, context):
        self.calls += 1
        return ClassifierVerdict(ReviewDecision.ALLOW, "允许")


class TestBashToolCatalog:
    def test_bash_registered_with_sandbox_label_and_strict_schema(self) -> None:
        catalog = ToolCatalog.default()
        definition = catalog.get("Bash")
        assert definition is not None
        assert definition.mcp_server == "sandbox-bash"
        assert catalog.mcp_server_for("Bash") == "sandbox-bash"
        assert definition.side_effecting is True
        assert "草稿" in definition.description
        schema = definition.args_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema["required"] == ["command"]
        props = schema["properties"]
        assert set(props) == {"command", "timeout", "run_in_background"}
        assert props["command"]["type"] == "string"
        assert props["command"]["minLength"] == 1
        assert props["command"]["maxLength"] == 20000
        assert props["timeout"]["type"] == "integer"
        assert props["timeout"]["minimum"] == 1
        assert props["timeout"]["maximum"] == 120
        assert props["timeout"]["default"] == 60
        assert props["run_in_background"]["type"] == "boolean"
        assert props["run_in_background"]["default"] is False

    async def test_bash_is_never_a_builtin_exempt_tool_or_publication_gate(self) -> None:
        skills = SkillRegistry.default()
        assert "Bash" not in BUILTIN_TOOL_NAMES
        assert SkillActivationCommands(skills).handles("Bash") is False
        catalog = ToolCatalog.default()
        rules = DeterministicReviewRules.default(skills, catalog)
        policy = ReviewPolicy(rules, None)
        context = ReviewContext(
            tenant_id="t1",
            user_id="u1",
            session_id="s1",
            active_skills=("numerical_modeling",),
        )
        request = ReviewRequest("tc-1", "Bash", {"command": "python3 draft.py"})
        outcome = await policy.review(request, context)
        assert outcome.decision == ReviewDecision.ALLOW
        assert outcome.rule != "builtin_tool"
        assert outcome.rule != "consequential_publication"

    def test_argument_schema_enforces_bash_contract(self) -> None:
        rule = ArgumentSchemaRule(ToolCatalog.default())
        context = ReviewContext(
            tenant_id="t1", user_id="u1", session_id="s1", active_skills=("numerical_modeling",)
        )
        for good in (
            {"command": "echo hi"},
            {"command": "python3 draft.py", "timeout": 1, "run_in_background": False},
            {"command": "python3 draft.py", "timeout": 120, "run_in_background": True},
        ):
            assert rule.check(ReviewRequest("c1", "Bash", good), context) is None
        for bad in (
            {},
            {"command": ""},
            {"command": "x" * 20001},
            {"command": "echo hi", "timeout": 0},
            {"command": "echo hi", "timeout": 121},
            {"command": "echo hi", "timeout": True},
            {"command": "echo hi", "run_in_background": "false"},
            {"command": "echo hi", "workspace_id": "other"},
            {"command": "echo hi", "session_id": "other"},
            {"command": "echo hi", "tenant_id": "other"},
        ):
            assert rule.check(ReviewRequest("c1", "Bash", bad), context) is not None


class TestNumericalModelingSkill:
    def test_skill_has_exact_five_frontmatter_keys_and_numerical_binding(self) -> None:
        registry = SkillRegistry.default()
        catalog = ToolCatalog.default()
        registry.validate_bound_tools(catalog)
        skill = registry.get("numerical_modeling")
        assert skill is not None
        assert skill.name == "数值建模与实验规划"
        bound = [
            "Bash",
            "solve_model",
            "get_run_result",
            "validate_experiment_planning_report",
            "search_experiment_planning_reports",
            "submit_experiment_planning_report",
        ]
        assert skill.bound_tools == tuple(bound)
        raw = (SKILLS_DIRECTORY / "numerical_modeling" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        metadata = yaml.safe_load(raw.split("---", 2)[1])
        assert set(metadata) == {
            "name",
            "description",
            "bound_tools",
            "input_conventions",
            "output_conventions",
        }
        assert metadata["bound_tools"] == bound
        assert "探索" in skill.instructions
        assert "正式" in skill.instructions
        tools = registry.tools_for(["numerical_modeling"])
        assert set(bound) <= tools
        assert "get_validation_report" not in tools

    def test_capability_whitelist_gates_bash_by_active_skill_or_scope(self) -> None:
        rule = CapabilityWhitelistRule(SkillRegistry.default())
        base = dict(tenant_id="t1", user_id="u1", session_id="s1")
        req = ReviewRequest("c1", "Bash", {"command": "echo 1"})
        inactive = ReviewContext(**base, active_skills=())
        denied = rule.check(req, inactive)
        assert denied is not None and denied.rule == "capability_whitelist"
        active = ReviewContext(**base, active_skills=("numerical_modeling",))
        assert rule.check(req, active) is None
        allowed_tm = ReviewContext(
            **base, active_skills=(), allowed_tools=("Bash",), actor_kind="teammate"
        )
        assert rule.check(req, allowed_tm) is None
        denied_tm = ReviewContext(
            **base,
            active_skills=(),
            allowed_tools=("search_compounds",),
            actor_kind="teammate",
        )
        assert rule.check(req, denied_tm) is not None


class TestBashCommandPolicyRule:
    def make_context(self, **kwargs) -> ReviewContext:
        base = {
            "tenant_id": "t1",
            "user_id": "u1",
            "session_id": "s1",
            "active_skills": ("numerical_modeling",),
        }
        base.update(kwargs)
        return ReviewContext(**base)

    @pytest.mark.parametrize(
        "command",
        [
            "",
            "   \n",
            "cat /var/run/docker.sock",
            "ls -la /run/docker.sock",
            "ls /run/containerd/containerd.sock",
            "cat /proc/1/root/etc/passwd",
            "cat /proc/self/environ",
            "cat /proc/kcore",
            "cat /proc/sys/kernel/core_pattern",
            "echo 1 > /sys/kernel/uevent_helper",
            "dd if=/dev/sda of=/tmp/x",
            "cat /dev/nvme0n1",
            "ls /host/etc/shadow",
            "nsenter --target 1 --mount",
        ],
    )
    def test_forbidden_patterns_denied_with_pure_chinese_reason(self, command: str) -> None:
        rule = BashCommandPolicyRule()
        violation = rule.check(
            ReviewRequest("c1", "Bash", {"command": command}), self.make_context()
        )
        assert violation is not None
        assert violation.rule == "bash_command_policy"
        assert violation.code == "BASH_COMMAND_FORBIDDEN"
        assert violation.message.strip()
        assert not any(ch.isascii() and ch.isalpha() for ch in violation.message)

    @pytest.mark.parametrize(
        "command",
        [
            "python3 -c \"import numpy as np; print(np.linalg.norm([3,4]))\"",
            (
                "cat > draft.py <<'EOF'\nimport pandas as pd\n"
                "print(pd.__version__)\nEOF\npython3 draft.py"
            ),
            "cat draft.py | head -n 20 && tail -n 50 logs/draft-abc.log",
            "ls -la /workspace && python3 -c 'import os; print(os.cpu_count())'",
            "echo 'token = compute_key()'",
        ],
    )
    def test_normal_draft_commands_allowed_by_policy_and_sensitive_rule(
        self, command: str
    ) -> None:
        req = ReviewRequest("c1", "Bash", {"command": command})
        ctx = self.make_context()
        assert BashCommandPolicyRule().check(req, ctx) is None
        assert SensitiveFieldRule().check(req, ctx) is None

    def test_rule_ignores_other_tools(self) -> None:
        req = ReviewRequest("c1", "search_compounds", {"command": "docker.sock"})
        assert BashCommandPolicyRule().check(req, self.make_context()) is None

    async def test_rule_order_between_sensitive_and_rate_limit_and_deny_skips_classifier(
        self,
    ) -> None:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        rules = DeterministicReviewRules.default(skills, catalog)
        classifier = SpyClassifier()

        both_sensitive_and_bash = ReviewRequest(
            "c1",
            "Bash",
            {"command": "-----BEGIN PRIVATE KEY-----\n/dev/sda"},
        )
        evaluation = rules.evaluate(both_sensitive_and_bash, self.make_context())
        assert evaluation.primary is not None
        assert evaluation.primary.rule == "sensitive_field"

        rate_context = self.make_context(
            recent_call_times=tuple([datetime.now(UTC) - timedelta(seconds=1)]),
            max_calls_per_window=1,
        )
        policy_with_limit = ReviewPolicy(rules, classifier, max_calls_per_window=1)
        forbidden_and_rate = ReviewRequest(
            "c2", "Bash", {"command": "cat /var/run/docker.sock"}
        )
        outcome = await policy_with_limit.review(forbidden_and_rate, rate_context)
        assert outcome.decision == ReviewDecision.DENY
        assert outcome.rule == "bash_command_policy"
        assert outcome.code == "BASH_COMMAND_FORBIDDEN"
        assert classifier.calls == 0

        allowed_due_rate = ReviewRequest("c3", "Bash", {"command": "python3 draft.py"})
        outcome2 = await policy_with_limit.review(allowed_due_rate, rate_context)
        assert outcome2.decision == ReviewDecision.DENY
        assert outcome2.rule == "call_rate"

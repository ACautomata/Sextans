from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from presentation_test_support import StaticSourceToolResultReader
from runtime.app.presentation import (
    PresentationContext,
    PresentationOutcome,
    PresentationRules,
)
from runtime.app.presentation_rules import PresentationRulesConfigLoader
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    PresentationDecision,
    PresentationRecord,
)


class CapturingRulesClassifier:
    def __init__(self, outcome: PresentationOutcome) -> None:
        self.outcome = outcome
        self.contexts: list[PresentationContext] = []

    async def classify(self, descriptor: Any, context: PresentationContext) -> PresentationOutcome:
        self.contexts.append(context)
        return self.outcome


class TestPresentationRulesConfigLoader:
    def test_repo_rules_config_loads_versioned_three_tier_chinese_lists(self) -> None:
        rules = PresentationRulesConfigLoader().load()

        assert rules.version.startswith("sextans-presentation-rules-")
        assert rules.source.endswith("presentation_rules.json")
        for tier in (rules.hard_deny, rules.soft_deny, rules.allow):
            assert tier and all(isinstance(item, str) and item.strip() for item in tier)
            assert any("一" <= ch <= "鿿" for item in tier for ch in item)
        assert "数值" in " ".join(rules.hard_deny)

    def test_repo_rules_cover_artifact_three_tier_presentation(self) -> None:
        rules = PresentationRulesConfigLoader().load()

        hard = " ".join(rules.hard_deny)
        assert "配比" in hard
        assert "工艺参数" in hard
        assert "步骤" in hard
        assert "物料清单" in hard
        assert "用户意图" in hard

        soft = " ".join(rules.soft_deny)
        assert "产物" in soft
        assert "受控组件" in soft

        allow = " ".join(rules.allow)
        for label in ("候选分子", "候选配方", "实验方案"):
            assert label in allow
        assert "受控组件" in allow
        assert "source_tool_call_ids" in allow

    @pytest.mark.parametrize(
        "payload",
        [
            {"version": "", "hard_deny": ["a"], "soft_deny": ["b"], "allow": ["c"]},
            {"version": "v1", "soft_deny": ["b"], "allow": ["c"]},
            {
                "version": "v1",
                "hard_deny": ["a"],
                "soft_deny": "not-a-list",
                "allow": ["c"],
            },
            {
                "version": "v1",
                "hard_deny": [""],
                "soft_deny": ["b"],
                "allow": ["c"],
            },
        ],
    )
    def test_loader_rejects_invalid_config_structure(
        self, tmp_path: Path, payload: dict[str, Any]
    ) -> None:
        config = tmp_path / "presentation_rules.json"
        config.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        with pytest.raises(RuntimeError):
            PresentationRulesConfigLoader(config).load()

    def test_loader_rejects_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError):
            PresentationRulesConfigLoader(tmp_path / "absent.json").load()


class TestGateRulesAuditPropagation:
    def rules(self) -> PresentationRules:
        return PresentationRules(
            version="sextans-presentation-rules-test.v1",
            hard_deny=("数值与来源不一致时拒绝",),
            soft_deny=("内容过长时降级",),
            allow=("来源一致时允许",),
            source="test/presentation_rules.json",
        )

    def context(self) -> PresentationContext:
        return PresentationContext(tenant_id="tenant-1", user_id="user-1", session_id="session-1")

    async def test_rules_version_and_source_reach_outcomes_and_classifier(self) -> None:
        rules = self.rules()
        classifier = CapturingRulesClassifier(
            PresentationOutcome(
                decision=PresentationDecision.ALLOW, reason="数值一致", rule_tier="allow"
            )
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            source_reader=StaticSourceToolResultReader(),
            rules_config=rules,
        )

        _d, allowed = await gate.review(self.args(), self.context())
        assert allowed.decision is PresentationDecision.ALLOW
        assert allowed.rules_version == rules.version
        assert allowed.rules_source == rules.source
        assert allowed.source_tool_call_ids == ("call-q1",)
        assert classifier.contexts[0].rules is rules

        record = PresentationRecord.model_validate(allowed.as_dict())
        assert record.rules_version == rules.version
        assert record.rules_source == rules.source
        assert record.source_tool_call_ids == ["call-q1"]

        _d, missing_annotation = await gate.review(
            {"descriptor": {**self.args()["descriptor"], "source_tool_call_ids": []}},
            self.context(),
        )
        assert missing_annotation.denied
        assert missing_annotation.rules_version == rules.version
        assert missing_annotation.rules_source == rules.source

        no_classifier = PresentationGateFactory.default().build(
            source_reader=StaticSourceToolResultReader(), rules_config=rules
        )
        _d, deterministic = await no_classifier.review(self.args(), self.context())
        assert deterministic.decision is PresentationDecision.ALLOW
        assert deterministic.rules_version == rules.version
        assert deterministic.rules_source == rules.source

    async def test_source_denial_carries_hard_deny_tier_and_rules_version(self) -> None:
        rules = self.rules()
        gate = PresentationGateFactory.default().build(
            source_reader=StaticSourceToolResultReader({}, allow_default=False),
            rules_config=rules,
        )

        _d, outcome = await gate.review(self.args(), self.context())

        assert outcome.denied
        assert outcome.code == "SOURCE_RECORD_MISSING"
        assert outcome.rule_tier == "hard_deny"
        assert outcome.rules_version == rules.version
        assert outcome.rules_source == rules.source

    def args(self) -> dict[str, Any]:
        return {
            "descriptor": {
                "schema_version": INTERFACE_SCHEMA_VERSION,
                "kind": INTERFACE_KIND,
                "library": INTERFACE_LIBRARY,
                "library_version": INTERFACE_LIBRARY_VERSION,
                "program": 'root = Col([Table(["数值"], [[88.06]])])',
                "source_tool_call_ids": ["call-q1"],
            }
        }

    @pytest.mark.parametrize(
        ("verdict", "expected_tier"),
        [
            (
                PresentationOutcome(
                    decision=PresentationDecision.DENY,
                    reason="界面数值与来源不一致",
                    rule="presentation_classifier",
                    code=None,
                ),
                "hard_deny",
            ),
            (
                PresentationOutcome(
                    decision=PresentationDecision.DOWNGRADE,
                    reason="展示过长，改为文字说明",
                    rule="presentation_classifier",
                    code=None,
                ),
                "soft_deny",
            ),
            (
                PresentationOutcome(
                    decision=PresentationDecision.ALLOW,
                    reason="符合要求",
                    rule="presentation_classifier",
                    rule_tier="bogus",
                ),
                "allow",
            ),
        ],
    )
    async def test_verdict_without_valid_tier_gets_decision_default_tier(
        self, verdict: PresentationOutcome, expected_tier: str
    ) -> None:
        gate = PresentationGateFactory.default().build(
            classifier=CapturingRulesClassifier(verdict),
            source_reader=StaticSourceToolResultReader(),
            rules_config=self.rules(),
        )

        _d, outcome = await gate.review(self.args(), self.context())

        assert outcome.rule_tier == expected_tier
        assert outcome.rules_version == self.rules().version
        assert outcome.source_tool_call_ids == ("call-q1",)
        PresentationRecord.model_validate(outcome.as_dict())

    async def test_deterministic_downgrade_and_default_rules_config_have_tier_and_version(
        self,
    ) -> None:
        long_program = 'root = Col([Text("' + "甲" * 8100 + '")])'
        gate = PresentationGateFactory.default().build(
            source_reader=StaticSourceToolResultReader()
        )
        args = self.args()
        args["descriptor"]["program"] = long_program

        _d, outcome = await gate.review(args, self.context())

        assert outcome is not None and outcome.decision is PresentationDecision.DOWNGRADE
        assert outcome.rule_tier == "soft_deny"
        assert outcome.rules_version
        assert outcome.rules_source
        assert PresentationRulesConfigLoader().load().version == outcome.rules_version

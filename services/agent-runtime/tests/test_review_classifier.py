from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from runtime.app.config import Settings
from runtime.app.llm import ScriptedChatModel
from runtime.app.review.classifier import (
    LlmReviewClassifier,
    ReplayReviewClassifier,
    ScriptedReviewClassifier,
)
from runtime.app.review.model import (
    ClassifierVerdict,
    ReviewContext,
    ReviewRequest,
)
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import ReviewDecision

FIXTURES = Path(__file__).parent / "fixtures"


class RecordingClassifier:
    def __init__(self, verdict: ClassifierVerdict | None = None, error: Exception | None = None):
        self.calls: list[ReviewRequest] = []
        self._verdict = verdict or ClassifierVerdict(ReviewDecision.ALLOW, "分类器放行")
        self._error = error

    async def classify(self, request: ReviewRequest, context: ReviewContext) -> ClassifierVerdict:
        self.calls.append(request)
        if self._error is not None:
            raise self._error
        return self._verdict


class TestReviewClassifier:
    def make_context(self, **overrides) -> ReviewContext:
        defaults = {
            "tenant_id": "tenant-a",
            "user_id": "user-1",
            "session_id": "session-1",
            "active_skills": ("molecule_screening",),
            "review_mode": "auto",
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

    def make_policy(self, classifier: Any = None) -> ReviewPolicy:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        rules = DeterministicReviewRules.default(skills, catalog)
        return ReviewPolicy(rules, classifier)

    async def test_scripted_classifier_allows_routine_and_escalates_batch(self) -> None:
        classifier = ScriptedReviewClassifier()
        routine = await classifier.classify(self.make_request(), self.make_context())
        assert routine.decision == ReviewDecision.ALLOW

        batch = await classifier.classify(
            self.make_request(
                "compute_properties",
                {"smiles": [f"C{i}" for i in range(25)], "properties": ["mw"]},
            ),
            self.make_context(),
        )
        assert batch.decision == ReviewDecision.ESCALATE
        assert "批量" in batch.reason

    async def test_replay_classifier_matches_recorded_fixture(self) -> None:
        fixture = json.loads((FIXTURES / "review_classifier_replay.json").read_text())
        classifier = ReplayReviewClassifier.from_file(FIXTURES / "review_classifier_replay.json")
        for record in fixture["records"]:
            verdict = await classifier.classify(
                self.make_request(record["tool_name"], record["args"]), self.make_context()
            )
            assert verdict.decision == record["decision"]
            assert verdict.reason == record["reason"]
        with pytest.raises(LookupError):
            await classifier.classify(
                self.make_request("search_knowledge", {"query": "未录制"}), self.make_context()
            )

    async def test_llm_classifier_replays_recorded_model_outputs(self) -> None:
        fixture = json.loads((FIXTURES / "review_classifier_llm_replay.json").read_text())
        for record in fixture["records"]:
            model = ScriptedChatModel(responder=lambda messages, out=record["model_output"]: out)
            classifier = LlmReviewClassifier(model)
            verdict = await classifier.classify(
                self.make_request(record["request"]["tool_name"], record["request"]["args"]),
                self.make_context(),
            )
            assert verdict.decision == record["decision"]
            assert verdict.reason == record["reason"]

    async def test_llm_classifier_escalates_when_output_is_unparseable(self) -> None:
        model = ScriptedChatModel(responder=lambda messages: "我不确定")
        verdict = await LlmReviewClassifier(model).classify(
            self.make_request(), self.make_context()
        )
        assert verdict.decision == ReviewDecision.ESCALATE

    async def test_policy_rules_deny_wins_and_classifier_is_not_called(self) -> None:
        classifier = RecordingClassifier()
        policy = self.make_policy(classifier)
        outcome = await policy.review(
            self.make_request("search_compounds", {"query": ""}), self.make_context()
        )
        assert outcome.decision == ReviewDecision.DENY
        assert outcome.source == "rules"
        assert outcome.code == "INVALID_ARGUMENTS"
        assert classifier.calls == []

    async def test_policy_skips_classifier_when_requested(self) -> None:
        classifier = RecordingClassifier()
        outcome = await self.make_policy(classifier).review(
            self.make_request(), self.make_context(), use_classifier=False
        )
        assert outcome.decision == "allow"
        assert outcome.rule == "deterministic_rules"
        assert classifier.calls == []

    async def test_policy_manual_mode_escalates_after_rules_pass(self) -> None:
        classifier = RecordingClassifier()
        policy = self.make_policy(classifier)
        outcome = await policy.review(self.make_request(), self.make_context(review_mode="manual"))
        assert outcome.decision == ReviewDecision.ESCALATE
        assert outcome.rule == "manual_mode"
        assert classifier.calls == []

    async def test_policy_allows_when_classifier_disabled(self) -> None:
        outcome = await self.make_policy(None).review(self.make_request(), self.make_context())
        assert outcome.decision == ReviewDecision.ALLOW
        assert outcome.rule == "deterministic_rules"

    async def test_policy_passes_classifier_verdicts_through(self) -> None:
        for decision in (ReviewDecision.ALLOW, ReviewDecision.ESCALATE, ReviewDecision.DENY):
            classifier = RecordingClassifier(ClassifierVerdict(decision, f"分类器决定 {decision}"))
            outcome = await self.make_policy(classifier).review(
                self.make_request(), self.make_context()
            )
            assert outcome.decision == decision
            assert outcome.reason == f"分类器决定 {decision}"
            assert outcome.source == "classifier"
            assert len(classifier.calls) == 1

    async def test_policy_escalates_when_classifier_fails(self) -> None:
        classifier = RecordingClassifier(error=RuntimeError("model down"))
        outcome = await self.make_policy(classifier).review(
            self.make_request(), self.make_context()
        )
        assert outcome.decision == ReviewDecision.ESCALATE
        assert outcome.rule == "classifier_unavailable"

    def test_settings_review_classifier_toggle_and_rate_limit(self, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        monkeypatch.delenv("REVIEW_CLASSIFIER_ENABLED", raising=False)
        monkeypatch.delenv("REVIEW_CALL_RATE_LIMIT", raising=False)
        settings = Settings.from_env()
        assert settings.review_classifier_enabled is True
        assert settings.review_call_rate_limit == 30

        monkeypatch.setenv("REVIEW_CLASSIFIER_ENABLED", "false")
        monkeypatch.setenv("REVIEW_CALL_RATE_LIMIT", "5")
        monkeypatch.setenv("REVIEW_CALL_RATE_WINDOW_SECONDS", "30")
        settings = Settings.from_env()
        assert settings.review_classifier_enabled is False
        assert settings.review_call_rate_limit == 5
        assert settings.review_call_rate_window_seconds == 30

    async def test_verified_publication_still_requires_independent_human_confirmation(self) -> None:

        policy = ReviewPolicy(
            DeterministicReviewRules.default(SkillRegistry.default(), ToolCatalog.default())
        )
        outcome = await policy.review(
            ReviewRequest(
                tool_call_id="call-127",
                tool_name="validate_and_publish_formulation",
                args={"components": [{"name": "碳酸乙烯酯", "ratio": 1.0}]},
            ),
            ReviewContext(
                tenant_id="tenant-1",
                user_id="user-1",
                session_id="session-1",
                active_skills=("formulation_rules",),
            ),
        )
        assert outcome.decision == "escalate"
        assert outcome.rule == "consequential_publication"

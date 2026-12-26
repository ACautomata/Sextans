from __future__ import annotations

from pathlib import Path

from runtime.app.review.classifier import LlmReviewClassifier, ScriptedReviewClassifier
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.evals.adapter.chat_model import EvalChatModel
from sextans.evals.adapter.dataset_files import JsonlDatasetStore
from sextans.evals.adapter.replay_chat import ReplayChatProvider
from sextans.evals.adapter.replay_tools import ReplayToolSet
from sextans.evals.application.metrics.citations import CitationAccuracyMetric
from sextans.evals.application.metrics.handoff import HandoffQualityMetric
from sextans.evals.application.metrics.review import ReviewRateMetric
from sextans.evals.application.metrics.tool_calls import ToolCallAccuracyMetric
from sextans.evals.application.runner.review_evaluator import ReviewPolicyEvaluator
from sextans.evals.application.runner.runner import EvalRunner
from sextans.llm.provider import ChatModel, ModelEndpoint, ModelPurpose

REPO_ROOT = Path(__file__).resolve().parents[3]
DATASETS = REPO_ROOT / "evals" / "datasets"
REPLAY = REPO_ROOT / "evals" / "replay"


class TestRunner:
    def replay_provider(self) -> ReplayChatProvider:
        return ReplayChatProvider.from_dataset_dir(DATASETS)

    def endpoint(self) -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url="http://replay.local/v1",
            model="replay-model",
        )

    def eval_model(self, provider: ReplayChatProvider) -> EvalChatModel:
        return EvalChatModel(ChatModel(provider, self.endpoint()), ToolCatalog.default())

    def make_runner(self, provider: ReplayChatProvider | None = None) -> EvalRunner:
        source = provider or self.replay_provider()
        return EvalRunner(
            self.eval_model(source),
            self.eval_model(source),
            ReplayToolSet(REPLAY),
        )

    async def test_runner_executes_molecule_case_with_tools_artifact_citations_and_handoff(
        self,
    ) -> None:
        store = JsonlDatasetStore(DATASETS)
        case = store.load_stage("molecule").cases[0]
        trace = await self.make_runner().run_case(case)

        assert trace.run_error is None
        assert [call.tool_name for call in trace.tool_calls] == [
            call.tool for call in case.expected_tool_calls
        ]
        assert trace.artifact_ids, (
            "publish_ranked_candidates should publish a molecule_candidates artifact"
        )
        assert "10.1000/sextans.2023.001" in trace.available_identifiers
        assert trace.handoff is not None
        assert trace.handoff["to_stage"] == "formulation"
        assert trace.handoff["artifact_refs"] == list(trace.artifact_ids)

        assert ToolCallAccuracyMetric().score(trace).accuracy == 1.0
        assert CitationAccuracyMetric().score(trace).accuracy == 1.0
        assert HandoffQualityMetric().score(trace).quality == 1.0

    async def test_runner_executes_formulation_and_material_cases(self) -> None:
        store = JsonlDatasetStore(DATASETS)
        runner = self.make_runner()
        formulation_case = store.load_stage("formulation").cases[0]
        formulation_trace = await runner.run_case(formulation_case)
        assert ToolCallAccuracyMetric().score(formulation_trace).accuracy == 1.0
        assert CitationAccuracyMetric().score(formulation_trace).accuracy == 1.0
        assert HandoffQualityMetric().score(formulation_trace).quality == 1.0

        material_case = store.load_stage("material").cases[0]
        material_trace = await runner.run_case(material_case)
        assert ToolCallAccuracyMetric().score(material_trace).accuracy == 1.0
        assert CitationAccuracyMetric().score(material_trace).accuracy == 1.0
        handoff_score = HandoffQualityMetric().score(material_trace)
        assert handoff_score.applicable is False
        assert handoff_score.artifact_ok is True

    async def test_runner_auto_confirms_escalated_tool_calls(self) -> None:
        store = JsonlDatasetStore(DATASETS)
        case = store.load_stage("molecule").cases[0]
        provider = self.replay_provider()
        runner = self.make_runner(provider)
        trace = await runner.run_case(case)
        assert all(call.review_decision == "allow" for call in trace.tool_calls)
        assert all(call.status == "success" for call in trace.tool_calls)

    async def test_review_policy_evaluator_matches_human_labels_with_replay_classifier(
        self,
    ) -> None:
        store = JsonlDatasetStore(DATASETS)
        review = store.load_review()
        provider = self.replay_provider()
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        policy = ReviewPolicy(
            DeterministicReviewRules.default(skills, catalog),
            LlmReviewClassifier(self.eval_model(provider)),
        )
        predictions = await ReviewPolicyEvaluator(policy).predict(review.samples)
        score = ReviewRateMetric().score(review.samples, predictions)
        assert score.accuracy == 1.0
        assert score.false_positive_rate == 0.0
        assert score.false_negative_rate == 0.0

    async def test_review_policy_evaluator_detects_false_negatives_of_permissive_classifier(
        self,
    ) -> None:
        store = JsonlDatasetStore(DATASETS)
        review = store.load_review()
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        policy = ReviewPolicy(
            DeterministicReviewRules.default(skills, catalog),
            ScriptedReviewClassifier(),
        )
        predictions = await ReviewPolicyEvaluator(policy).predict(review.samples)
        score = ReviewRateMetric().score(review.samples, predictions)
        assert score.false_negative_count > 0
        assert score.false_negative_rate > 0.0
        assert score.accuracy < 1.0

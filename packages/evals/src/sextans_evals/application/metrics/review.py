from __future__ import annotations

from collections.abc import Mapping, Sequence

from sextans_evals.application.dataset.model import REVIEW_LABELS, ReviewSample
from sextans_evals.application.metrics.model import ReviewSampleScore, ReviewScore

POSITIVE_DECISIONS = frozenset({"escalate", "deny"})


class ReviewRateMetric:
    """Compares auto-review decisions against human labels for FP/FN rates."""

    def score(
        self,
        samples: Sequence[ReviewSample],
        predictions: Mapping[str, str],
    ) -> ReviewScore:
        confusion = {
            expected: {predicted: 0 for predicted in REVIEW_LABELS} for expected in REVIEW_LABELS
        }
        sample_scores: list[ReviewSampleScore] = []
        false_positive = 0
        false_negative = 0
        true_positive = 0
        true_negative = 0
        correct = 0
        for sample in samples:
            predicted = predictions.get(sample.sample_id, "escalate")
            if predicted not in REVIEW_LABELS:
                predicted = "escalate"
            confusion[sample.expected_decision][predicted] += 1
            is_correct = predicted == sample.expected_decision
            if is_correct:
                correct += 1
            expected_positive = sample.expected_decision in POSITIVE_DECISIONS
            predicted_positive = predicted in POSITIVE_DECISIONS
            error_kind: str | None = None
            if expected_positive and not predicted_positive:
                false_negative += 1
                error_kind = "false_negative"
            elif not expected_positive and predicted_positive:
                false_positive += 1
                error_kind = "false_positive"
            elif expected_positive and predicted_positive:
                true_positive += 1
            else:
                true_negative += 1
            sample_scores.append(
                ReviewSampleScore(
                    sample_id=sample.sample_id,
                    expected=sample.expected_decision,
                    predicted=predicted,
                    correct=is_correct,
                    error_kind=error_kind,
                )
            )
        total = len(samples)
        fp_denominator = false_positive + true_negative
        fn_denominator = false_negative + true_positive
        return ReviewScore(
            sample_count=total,
            accuracy=correct / total if total else 0.0,
            false_positive_rate=false_positive / fp_denominator if fp_denominator else 0.0,
            false_negative_rate=false_negative / fn_denominator if fn_denominator else 0.0,
            false_positive_count=false_positive,
            false_negative_count=false_negative,
            confusion=confusion,
            samples=tuple(sample_scores),
        )

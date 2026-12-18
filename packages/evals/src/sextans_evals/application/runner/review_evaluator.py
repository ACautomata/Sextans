from __future__ import annotations

from collections.abc import Sequence

from runtime_app.review.model import ReviewContext, ReviewRequest
from runtime_app.review.policy import ReviewPolicy

from sextans_evals.application.dataset.model import ReviewSample

EVAL_TENANT_ID = "0190f000-0000-7000-8000-0000000000e1"
EVAL_USER_ID = "0190f000-0000-7000-8000-0000000000e2"


class ReviewPolicyEvaluator:
    """Runs the production review policy on human-labeled samples and returns predictions."""

    def __init__(self, policy: ReviewPolicy) -> None:
        self._policy = policy

    async def predict(self, samples: Sequence[ReviewSample]) -> dict[str, str]:
        predictions: dict[str, str] = {}
        for sample in samples:
            request = ReviewRequest(
                tool_call_id=sample.sample_id,
                tool_name=sample.tool_name,
                args=dict(sample.args),
            )
            context = ReviewContext(
                tenant_id=EVAL_TENANT_ID,
                user_id=EVAL_USER_ID,
                session_id=f"eval-{sample.sample_id}",
                active_skills=tuple(sample.active_skills),
                review_mode=sample.review_mode,
            )
            outcome = await self._policy.review(request, context)
            predictions[sample.sample_id] = outcome.decision.value
        return predictions

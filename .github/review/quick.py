"""Run inside the PR-Agent image with no GitHub credentials or repository mount."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from model import Report
from pr_agent.algo.ai_handlers.litellm_ai_handler import LiteLLMAIHandler
from pr_agent.algo.pr_processing import retry_with_fallback_models
from pr_agent.config_loader import get_settings
from pr_agent.log import setup_logger


class ChatHandler(Protocol):
    async def chat_completion(
        self, *, model: str, system: str, user: str, temperature: float
    ) -> tuple[str, str]: ...


@dataclass(frozen=True)
class ReviewInputs:
    policy: str
    schema: str
    context: str
    patch: str
    receipt: str

    @classmethod
    def load(cls, directory: Path, policy: Path) -> ReviewInputs:
        plan = json.loads((directory / "plan.json").read_text())
        return cls(
            policy=policy.read_text(),
            schema=(directory / "schema.json").read_text(),
            context=(directory / "context.json").read_text(),
            patch=(directory / "patch.txt").read_text(),
            receipt=plan["receipt"],
        )

    def system_prompt(self) -> str:
        return f"You are PR-Agent.\n{self.policy}\nJSON schema:\n{self.schema}"

    def user_prompt(self, rejection: str = "") -> str:
        prompt = f"PR context:\n{self.context}\nPatch:\n{self.patch}"
        if rejection:
            prompt += (
                f"\n\nYour previous response was rejected: {rejection}\n"
                "Return the complete corrected JSON object only."
            )
        return prompt


class QuickReview:
    MAX_ATTEMPTS = 3

    def __init__(self, directory: Path, handler: ChatHandler, policy: Path = Path("/REVIEW.md")):
        self.directory = directory
        self.handler = handler
        self.policy = policy

    async def run(self) -> None:
        text = await retry_with_fallback_models(self.predict)
        (self.directory / "quick.json").write_text(text)

    async def predict(self, model: str) -> str:
        inputs = ReviewInputs.load(self.directory, self.policy)
        rejection = ""
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            text, reason = await self.handler.chat_completion(
                model=model,
                system=inputs.system_prompt(),
                user=inputs.user_prompt(rejection),
                temperature=0.2,
            )
            if reason != "stop":
                raise ValueError("PR-Agent did not complete the review")
            try:
                return self.accept(text, inputs.receipt)
            except (TypeError, ValueError) as error:
                if attempt == self.MAX_ATTEMPTS:
                    raise ValueError(
                        f"PR-Agent returned an invalid review after {self.MAX_ATTEMPTS} "
                        f"attempts: {error}"
                    ) from error
                rejection = str(error) or error.__class__.__name__
        raise ValueError("PR-Agent returned an invalid review")

    @staticmethod
    def accept(text: str, receipt: str) -> str:
        cleaned = text.strip().removeprefix("```json").removesuffix("```").strip()
        data = json.loads(cleaned)
        if not isinstance(data, dict):
            raise ValueError("Review must be a JSON object")
        Report(**data).validate(receipt)
        return cleaned


def main() -> None:
    setup_logger("WARNING")
    get_settings().set("litellm.turn_off_message_logging", True)
    config = get_settings().config
    config.model = "anthropic/glm-5.4"
    config.fallback_models = ["anthropic/glm-5.3-flash"]
    config.custom_model_max_tokens = 200000
    config.ai_timeout = 21600
    config.publish_output = False
    directory = Path("/review")
    asyncio.run(QuickReview(directory, LiteLLMAIHandler()).run())


if __name__ == "__main__":
    main()

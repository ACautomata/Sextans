"""Exercise the PR-Agent quick review validation and retry loop without the package."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
QUICK = ROOT / ".github" / "review" / "quick.py"
MODEL = ROOT / ".github" / "review" / "model.py"
RECEIPT = "0123456789abcdef"
FINDING = {
    "cause": "missing-close",
    "behavior": "release-on-error",
    "scope": "loader",
    "severity": "blocker",
    "path": "loader.py",
    "line": 1,
    "evidence": "On failure a handle leaks",
    "also": [],
    "acceptance": "Close all handles",
}


class ScriptedHandler:
    def __init__(self, responses: list[tuple[str, str]]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def chat_completion(
        self, *, model: str, system: str, user: str, temperature: float
    ) -> tuple[str, str]:
        self.prompts.append(user)
        return self.responses.pop(0)


class QuickModuleLoader:
    def module(self, name: str, **attributes: object) -> ModuleType:
        module = ModuleType(name)
        for key, value in attributes.items():
            setattr(module, key, value)
        return module

    def file(self, name: str, path: Path) -> ModuleType:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    def stubs(self) -> dict[str, ModuleType]:
        async def forward(predict: object) -> str:
            return await predict("test-model")

        log = self.module("pr_agent.log", setup_logger=mock.Mock())
        config = self.module("pr_agent.config_loader", get_settings=mock.Mock())
        processing = self.module(
            "pr_agent.algo.pr_processing", retry_with_fallback_models=forward
        )
        litellm = self.module(
            "pr_agent.algo.ai_handlers.litellm_ai_handler",
            LiteLLMAIHandler=mock.Mock(),
        )
        ai_handlers = self.module("pr_agent.algo.ai_handlers")
        ai_handlers.litellm_ai_handler = litellm
        algorithm = self.module("pr_agent.algo")
        algorithm.ai_handlers = ai_handlers
        algorithm.pr_processing = processing
        root = self.module("pr_agent")
        root.algo = algorithm
        root.config_loader = config
        root.log = log
        return {
            "pr_agent": root,
            "pr_agent.algo": algorithm,
            "pr_agent.algo.ai_handlers": ai_handlers,
            "pr_agent.algo.ai_handlers.litellm_ai_handler": litellm,
            "pr_agent.algo.pr_processing": processing,
            "pr_agent.config_loader": config,
            "pr_agent.log": log,
        }

    def load(self) -> ModuleType:
        with mock.patch.dict(sys.modules):
            sys.modules.update(self.stubs())
            self.file("model", MODEL)
            return self.file("quick_review", QUICK)


quick = QuickModuleLoader().load()
review_model = QuickModuleLoader().file("quick_review_model", MODEL)


class QuickReviewRetryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "review"
        self.directory.mkdir()
        self.policy = self.root / "REVIEW.md"
        self.policy.write_text("Review policy")
        (self.directory / "schema.json").write_text("{}")
        (self.directory / "context.json").write_text("{}")
        (self.directory / "patch.txt").write_text("Patch")
        (self.directory / "plan.json").write_text(json.dumps({"receipt": RECEIPT}))

    def report(self, **changes: object) -> dict:
        return {
            "description": "Update loader",
            "findings": [dict(FINDING)],
            "verified": [],
            "verdict": "blocked",
            "receipt": RECEIPT,
            **changes,
        }

    def answer(self, payload: object, reason: str = "stop") -> tuple[str, str]:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return f"```json\n{text}\n```", reason

    def review(self, handler: object) -> object:
        return quick.QuickReview(self.directory, handler, self.policy)

    def test_retries_invalid_finding_with_the_validation_error_in_the_prompt(self) -> None:
        broken = {key: value for key, value in FINDING.items() if key != "also"}
        handler = ScriptedHandler(
            [self.answer(self.report(findings=[broken])), self.answer(self.report())]
        )
        asyncio.run(self.review(handler).run())
        written = json.loads((self.directory / "quick.json").read_text())
        self.assertEqual(written, self.report())
        self.assertEqual(len(handler.prompts), 2)
        self.assertNotIn("rejected", handler.prompts[0])
        self.assertIn("rejected", handler.prompts[1])
        self.assertIn("missing ['also']", handler.prompts[1])

    def test_retries_malformed_json_and_non_object_payloads(self) -> None:
        handler = ScriptedHandler(
            [self.answer("{"), self.answer("[1, 2]"), self.answer(self.report())]
        )
        asyncio.run(self.review(handler).run())
        self.assertEqual(json.loads((self.directory / "quick.json").read_text()), self.report())
        self.assertEqual(len(handler.prompts), 3)
        self.assertIn("Expecting property name", handler.prompts[1])
        self.assertIn("Review must be a JSON object", handler.prompts[2])

    def test_gives_up_after_three_invalid_reviews(self) -> None:
        broken = self.report(findings=[dict(FINDING, line=0)])
        handler = ScriptedHandler([self.answer(broken)] * 3)
        with self.assertRaisesRegex(ValueError, "invalid review after 3 attempts"):
            asyncio.run(self.review(handler).run())
        self.assertEqual(len(handler.prompts), 3)
        self.assertIn("line must be a positive integer", handler.prompts[1])
        self.assertIn("line must be a positive integer", handler.prompts[2])
        self.assertFalse((self.directory / "quick.json").exists())

    def test_incomplete_response_propagates_without_retry(self) -> None:
        handler = ScriptedHandler([self.answer(self.report(), reason="length")])
        with self.assertRaisesRegex(ValueError, "did not complete"):
            asyncio.run(self.review(handler).run())
        self.assertEqual(len(handler.prompts), 1)
        self.assertFalse((self.directory / "quick.json").exists())

    def test_handler_exception_propagates_without_retry(self) -> None:
        handler = mock.AsyncMock()
        handler.chat_completion.side_effect = RuntimeError("network down")
        with self.assertRaisesRegex(RuntimeError, "network down"):
            asyncio.run(self.review(handler).run())
        handler.chat_completion.assert_awaited_once()
        self.assertFalse((self.directory / "quick.json").exists())

    def test_validation_messages_name_the_offending_field(self) -> None:
        review_model.Report(**self.report()).validate(RECEIPT)
        missing = {key: value for key, value in FINDING.items() if key != "also"}
        with self.assertRaisesRegex(ValueError, r"missing \['also'\]"):
            review_model.Report(**self.report(findings=[missing])).validate(RECEIPT)
        with self.assertRaisesRegex(ValueError, "line must be a positive integer"):
            review_model.Report(
                **self.report(findings=[dict(FINDING, line=0)])
            ).validate(RECEIPT)
        with self.assertRaisesRegex(ValueError, r"unexpected \['extra'\]"):
            review_model.Report(**self.report(findings=[dict(FINDING, extra="x")])).validate(
                RECEIPT
            )
        with self.assertRaisesRegex(ValueError, "severity must be"):
            review_model.Report(
                **self.report(findings=[dict(FINDING, severity="major")])
            ).validate(RECEIPT)


if __name__ == "__main__":
    unittest.main()

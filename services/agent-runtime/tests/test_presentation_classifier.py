from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from presentation_test_support import StaticSourceToolResultReader
from runtime.app.config import Settings
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.llm import ScriptedChatModel
from runtime.app.main import RuntimeApplication
from runtime.app.presentation import (
    PresentationContext,
    PresentationOutcome,
)
from runtime.app.presentation.classifier import (
    LlmPresentationClassifier,
    ScriptedPresentationClassifier,
)
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    InterfaceDescriptor,
    PresentationDecision,
)

VALID_PROGRAM = 'root = Col([Table(["名称"], [["候选 A"]])])'


class DescriptorFactory:
    def __call__(
        self,
        program: str = VALID_PROGRAM,
        source_tool_call_ids: list[str] | None = None,
    ) -> InterfaceDescriptor:
        return InterfaceDescriptor(
            schema_version=INTERFACE_SCHEMA_VERSION,
            kind=INTERFACE_KIND,
            library=INTERFACE_LIBRARY,
            library_version=INTERFACE_LIBRARY_VERSION,
            program=program,
            source_tool_call_ids=(
                ["call-1"] if source_tool_call_ids is None else source_tool_call_ids
            ),
        )


descriptor = DescriptorFactory()


class ContextFactory:
    def __call__(self) -> PresentationContext:
        return PresentationContext(tenant_id="tenant-1", user_id="user-1", session_id="session-1")


context = ContextFactory()


class JsonModelFactory:
    def __call__(self, reply: str) -> ScriptedChatModel:
        return ScriptedChatModel(responder=lambda _messages: reply)


class SlowClassifier:
    def __init__(self, delay: float) -> None:
        self._delay = delay

    async def classify(self, _descriptor: Any, _context: Any) -> PresentationOutcome:
        await asyncio.sleep(self._delay)
        return PresentationOutcome(
            decision=PresentationDecision.ALLOW, reason="放行", rule="presentation_classifier"
        )


class FailingClassifier:
    async def classify(self, _descriptor: Any, _context: Any) -> PresentationOutcome:
        raise RuntimeError("model down")


class TestLlmPresentationClassifier:
    @pytest.mark.parametrize(
        ("reply", "decision"),
        [
            ('{"decision": "allow", "reason": "符合当前展示范围"}', PresentationDecision.ALLOW),
            (
                '{"decision": "downgrade", "reason": "展示内容超出适合范围，已降级为文字说明"}',
                PresentationDecision.DOWNGRADE,
            ),
            (
                '```json\n{"decision": "deny", "reason": "该展示超出允许范围"}\n```',
                PresentationDecision.DENY,
            ),
        ],
    )
    async def test_parses_allow_downgrade_and_deny_with_business_reason(
        self, reply: str, decision: PresentationDecision
    ) -> None:
        classifier = LlmPresentationClassifier(JsonModelFactory()(reply))

        outcome = await classifier.classify(descriptor(), context())

        assert outcome.decision is decision
        assert outcome.reason
        assert outcome.source == "classifier"

    @pytest.mark.parametrize("reply", ["我不确定", '{"decision": "blocked"}', "{}", ""])
    async def test_unparseable_output_degrades_to_downgrade(self, reply: str) -> None:
        classifier = LlmPresentationClassifier(JsonModelFactory()(reply))

        outcome = await classifier.classify(descriptor(), context())

        assert outcome.decision is PresentationDecision.DOWNGRADE
        assert outcome.code == "CLASSIFIER_UNPARSEABLE"
        assert outcome.source == "classifier_unparseable"
        assert outcome.reason
        assert "分类器" not in outcome.reason

    async def test_scripted_chat_model_default_reply_handles_presentation_marker(self) -> None:
        classifier = LlmPresentationClassifier(ScriptedChatModel())

        outcome = await classifier.classify(descriptor(), context())

        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.reason

    def test_prompt_is_chinese_and_free_of_banned_terms(self) -> None:
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        banned = InterfaceLibrary.default().banned_terms
        for term in banned:
            assert term.lower() not in prompt.lower()
        assert "呈现" in prompt or "展示" in prompt
        assert "allow" in prompt and "downgrade" in prompt and "deny" in prompt
        assert "自由视图" in prompt
        assert "dataRef" in prompt
        assert "artifact:" in prompt
        assert "产物" in prompt

    def test_prompt_routes_data_critical_display_and_evidence_authority(self) -> None:
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        assert "dataRef" in prompt
        assert "query_record:" in prompt
        assert "自由视图" in prompt
        assert "受控组件" in prompt
        assert "转写" in prompt
        assert "文献依据" in prompt
        assert "权威载荷" in prompt
        assert "原文来源" in prompt
        assert "补写" in prompt

    async def test_sends_descriptor_program_to_model_with_system_prompt(self) -> None:
        seen: list[list[Any]] = []

        def responder(messages: list[Any]) -> str:
            seen.append(list(messages))
            return '{"decision": "allow", "reason": "符合当前展示范围"}'

        classifier = LlmPresentationClassifier(ScriptedChatModel(responder=responder))
        await classifier.classify(descriptor(), context())

        assert len(seen) == 1
        roles = [message.type for message in seen[0]]
        assert roles == ["system", "human"]
        assert LlmPresentationClassifier.SYSTEM_PROMPT in str(seen[0][0].content)
        payload = json.loads(str(seen[0][1].content))
        assert payload["descriptor"]["program"] == VALID_PROGRAM
        assert payload["task"]["session_id"] == "session-1"


class TestPresentationGateClassifierHandling:
    def args(self, program: str = VALID_PROGRAM) -> dict[str, Any]:
        return {"descriptor": descriptor(program).model_dump(mode="json")}

    async def test_classifier_reason_with_banned_or_internal_term_is_replaced_with_business_copy(
        self,
    ) -> None:
        for reason in ("LLM 认为需降级", "分类器建议降级", "presentation_classifier 命中"):
            classifier = LlmPresentationClassifier(
                JsonModelFactory()('{"decision": "downgrade", "reason": "' + reason + '"}')
            )
            gate = PresentationGateFactory.default().build(
                classifier=classifier, source_reader=StaticSourceToolResultReader()
            )

            _descriptor, outcome = await gate.review(self.args(), context())

            assert outcome.decision is PresentationDecision.DOWNGRADE
            assert outcome.reason
            text = outcome.reason.lower()
            for term in InterfaceLibrary.default().banned_terms:
                assert term.lower() not in text
            assert "分类器" not in outcome.reason
            assert "presentation_classifier" not in outcome.reason

    async def test_classifier_timeout_degrades_to_business_downgrade(self) -> None:
        gate = PresentationGateFactory.default().build(
            classifier=SlowClassifier(delay=0.2),
            timeout_seconds=0.01,
            source_reader=StaticSourceToolResultReader(),
        )

        _descriptor, outcome = await gate.review(self.args(), context())

        assert outcome.decision is PresentationDecision.DOWNGRADE
        assert outcome.code == "CLASSIFIER_TIMEOUT"
        assert outcome.source == "classifier_unavailable"
        assert outcome.reason

    async def test_classifier_exception_degrades_and_records_audit_source(self) -> None:
        gate = PresentationGateFactory.default().build(
            classifier=FailingClassifier(), source_reader=StaticSourceToolResultReader()
        )

        _descriptor, outcome = await gate.review(self.args(), context())

        assert outcome.decision is PresentationDecision.DOWNGRADE
        assert outcome.code == "CLASSIFIER_UNAVAILABLE"
        assert outcome.source == "classifier_unavailable"
        assert outcome.reason

    async def test_scripted_classifier_can_be_configured_per_decision(self) -> None:
        for decision in (
            PresentationDecision.ALLOW,
            PresentationDecision.DOWNGRADE,
            PresentationDecision.DENY,
        ):
            classifier = ScriptedPresentationClassifier(
                PresentationOutcome(
                    decision=decision, reason="脚本化呈现决策", rule="presentation_classifier"
                )
            )
            gate = PresentationGateFactory.default().build(
                classifier=classifier, source_reader=StaticSourceToolResultReader()
            )

            _descriptor, outcome = await gate.review(self.args(), context())

            assert outcome.decision is decision
            assert outcome.source == "classifier"
            assert outcome.reason == "脚本化呈现决策"


class TestRuntimePresentationClassifierWiring:
    def test_settings_presentation_classifier_toggle_and_timeout(self, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        monkeypatch.delenv("PRESENTATION_CLASSIFIER_ENABLED", raising=False)
        monkeypatch.delenv("PRESENTATION_CLASSIFIER_TIMEOUT_SECONDS", raising=False)
        settings = Settings.from_env()
        assert settings.presentation_classifier_enabled is True
        assert settings.presentation_classifier_timeout_seconds == 15.0

        monkeypatch.setenv("PRESENTATION_CLASSIFIER_ENABLED", "false")
        monkeypatch.setenv("PRESENTATION_CLASSIFIER_TIMEOUT_SECONDS", "2.5")
        settings = Settings.from_env()
        assert settings.presentation_classifier_enabled is False
        assert settings.presentation_classifier_timeout_seconds == 2.5

    def test_classifier_uses_presentation_review_model_purpose(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "secret",
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000/v1",
                "MODEL_NAME": "main-model",
                "AGENT_MAIN_MODEL": "main-model",
                "AUTO_REVIEW_MODEL": "review-model",
                "PRESENTATION_REVIEW_MODEL": "presentation-model",
            }
        )
        application = RuntimeApplication(settings)

        classifier = application._build_presentation_classifier()  # noqa: SLF001

        assert isinstance(classifier, LlmPresentationClassifier)
        assert classifier._llm.model_name == "presentation-model"  # noqa: SLF001

    def test_demo_and_disabled_modes_use_scripted_or_no_classifier(self) -> None:
        demo = RuntimeApplication(
            Settings.from_env({"INTERNAL_JWT_SECRET": "secret", "FAKE_LLM_SCRIPT": "molecule_demo"})
        )
        assert isinstance(
            demo._build_presentation_classifier(),
            ScriptedPresentationClassifier,  # noqa: SLF001
        )

        disabled = RuntimeApplication(
            Settings.from_env(
                {
                    "INTERNAL_JWT_SECRET": "secret",
                    "FAKE_LLM_SCRIPT": "molecule_demo",
                    "PRESENTATION_CLASSIFIER_ENABLED": "false",
                }
            )
        )
        assert disabled._build_presentation_classifier() is None  # noqa: SLF001

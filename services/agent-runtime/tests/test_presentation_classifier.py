from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from presentation_test_support import StaticSourceToolResultReader
from runtime.app.config import Settings
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.llm import ScriptedChatModel
from runtime.app.main import RuntimeApplication
from runtime.app.presentation import (
    PRESENTATION_FILTER_MARKER,
    PresentationContext,
    PresentationOutcome,
    PresentationRules,
    PresentationTranscriptBuilder,
)
from runtime.app.presentation.classifier import (
    LlmPresentationClassifier,
    ScriptedPresentationClassifier,
)
from runtime.app.presentation.model import SourceToolResult
from runtime.app.presentation_rules import PresentationRulesConfigLoader
from runtime.app.presentation_runtime import PresentationGateFactory
from runtime.app.skills.catalog import ToolCatalog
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


class TwoStageModel:
    """Scripted chat model answering stage-1 filter and stage-2 review separately."""

    def __init__(
        self, filter_reply: str, review_reply: str = '{"decision": "allow", "reason": "符合要求"}'
    ) -> None:
        self._filter_reply = filter_reply
        self._review_reply = review_reply
        self.seen: list[list[Any]] = []

    def __call__(self, messages: list[Any]) -> str:
        self.seen.append(list(messages))
        system = str(messages[0].content) if messages else ""
        if PRESENTATION_FILTER_MARKER in system:
            return self._filter_reply
        return self._review_reply

    def model(self) -> ScriptedChatModel:
        return ScriptedChatModel(responder=self)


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


class InvalidVerdictClassifier:
    def __init__(self, verdict: Any) -> None:
        self._verdict = verdict

    async def classify(self, _descriptor: Any, _context: Any) -> Any:
        return self._verdict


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
        stage = TwoStageModel("yes", reply)
        classifier = LlmPresentationClassifier(stage.model())

        outcome = await classifier.classify(descriptor(), context())

        assert outcome.decision is decision
        assert outcome.reason
        assert outcome.source == "classifier"
        assert len(stage.seen) == 2

    @pytest.mark.parametrize(
        ("filter_reply", "review_reply", "code"),
        [
            ("我不确定", '{"decision": "allow", "reason": "x"}', "CLASSIFIER_UNPARSEABLE"),
            ("", '{"decision": "allow", "reason": "x"}', "CLASSIFIER_UNPARSEABLE"),
            ("{}", '{"decision": "allow", "reason": "x"}', "CLASSIFIER_UNPARSEABLE"),
            (
                '{"decision": "allow"}',
                '{"decision": "allow", "reason": "x"}',
                "CLASSIFIER_UNPARSEABLE",
            ),
            ("maybe", '{"decision": "allow", "reason": "x"}', "CLASSIFIER_UNPARSEABLE"),
            ("yes", '{"reason": "缺少决策"}', "CLASSIFIER_UNPARSEABLE"),
            ("yes", "[]", "CLASSIFIER_UNPARSEABLE"),
            ("yes", "", "CLASSIFIER_UNPARSEABLE"),
            ("yes", '{"decision": "blocked", "reason": "非法决策"}', "CLASSIFIER_INVALID_DECISION"),
            ("yes", '{"decision": 123, "reason": "非字符串决策"}', "CLASSIFIER_INVALID_DECISION"),
        ],
    )
    async def test_unparseable_or_invalid_output_fails_closed_as_deny(
        self, filter_reply: str, review_reply: str, code: str
    ) -> None:
        stage = TwoStageModel(filter_reply, review_reply)
        classifier = LlmPresentationClassifier(stage.model(), model_name="presentation-test-model")

        outcome = await classifier.classify(descriptor(), context())

        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == code
        assert outcome.source == "classifier_unavailable"
        assert outcome.rule_tier == "hard_deny"
        assert outcome.classifier == "presentation-test-model"
        assert outcome.reason
        lowered = outcome.reason.lower()
        assert "分类器" not in outcome.reason
        assert "classifier" not in lowered
        assert code.lower() not in lowered
        if filter_reply.strip().lower() != "yes":
            assert len(stage.seen) == 1, "初筛未命中或不可解析时不应进入推理复核"
        else:
            assert len(stage.seen) == 2

    @pytest.mark.parametrize("filter_reply", ["no", "NO", " no\n", "```\nno\n```"])
    async def test_fast_filter_pass_allows_without_reasoning_stage(
        self, filter_reply: str
    ) -> None:
        stage = TwoStageModel(filter_reply, '{"decision": "deny", "reason": "不应调用"}')
        classifier = LlmPresentationClassifier(stage.model(), model_name="filter-model")

        outcome = await classifier.classify(descriptor(), context())

        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.reason
        assert outcome.source == "classifier"
        assert outcome.classifier == "filter-model"
        assert len(stage.seen) == 1
        assert PRESENTATION_FILTER_MARKER in str(stage.seen[0][0].content)

    @pytest.mark.parametrize(
        ("review_reply", "expected"),
        [
            (
                '{"decision": "deny", "reason": "数值与查询结果不一致", "rule_tier": "hard_deny"}',
                PresentationDecision.DENY,
            ),
            (
                '{"decision": "allow", "reason": "用户明确要求该排版"}',
                PresentationDecision.ALLOW,
            ),
        ],
    )
    async def test_flagged_filter_enters_reasoning_review_over_same_context(
        self, review_reply: str, expected: PresentationDecision
    ) -> None:
        stage = TwoStageModel("yes", review_reply)
        classifier = LlmPresentationClassifier(stage.model(), model_name="review-model")
        rules = PresentationRules(
            version="rules-v1",
            hard_deny=("数值不一致拒绝",),
            soft_deny=("排版过长降级",),
            allow=("来源一致允许",),
        )
        ctx = PresentationContext(
            tenant_id="tenant-1",
            user_id="user-1",
            session_id="session-1",
            user_messages=("请用表格展示",),
            tool_calls=({"tool_call_id": "call-1", "tool_name": "search", "args": {}},),
            mcp_results=({"tool_call_id": "call-1", "content": '{"purity": 99.9}'},),
            rules=rules,
        )

        outcome = await classifier.classify(descriptor(), ctx)

        assert outcome.decision is expected
        assert outcome.source == "classifier"
        assert outcome.classifier == "review-model"
        assert len(stage.seen) == 2
        first, second = stage.seen
        assert PRESENTATION_FILTER_MARKER in str(first[0].content)
        assert LlmPresentationClassifier.SYSTEM_PROMPT in str(second[0].content)
        assert str(first[1].content) == str(second[1].content)
        payload = json.loads(str(first[1].content))
        assert set(payload) == {
            "descriptor",
            "task",
            "authorization",
            "untrusted_facts",
            "rules",
        }
        assert payload["authorization"]["user_messages"] == ["请用表格展示"]
        assert payload["untrusted_facts"]["tool_results"][0]["content"] == '{"purity": 99.9}'
        assert payload["rules"]["version"] == "rules-v1"

    async def test_scripted_chat_model_default_reply_handles_presentation_marker(self) -> None:
        classifier = LlmPresentationClassifier(ScriptedChatModel())

        outcome = await classifier.classify(descriptor(), context())

        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.reason

    def test_prompt_is_chinese_and_free_of_banned_terms(self) -> None:
        banned = InterfaceLibrary.default().banned_terms
        prompts = (
            LlmPresentationClassifier.SYSTEM_PROMPT,
            LlmPresentationClassifier.FILTER_SYSTEM_PROMPT,
        )
        for prompt in prompts:
            for term in banned:
                assert term.lower() not in prompt.lower()
            assert "呈现" in prompt or "展示" in prompt
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        assert "allow" in prompt and "downgrade" in prompt and "deny" in prompt
        assert "自由视图" not in prompt
        assert "dataRef" not in prompt
        assert "HtmlView" not in prompt
        assert "产物" in prompt

    def test_filter_prompt_is_blocking_biased_yes_no(self) -> None:
        prompt = LlmPresentationClassifier.FILTER_SYSTEM_PROMPT
        assert PRESENTATION_FILTER_MARKER in prompt
        assert "yes" in prompt and "no" in prompt
        assert "拦截" in prompt or "阻塞" in prompt

    def test_prompt_routes_artifacts_to_controlled_components_with_source(self) -> None:
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        for marker in (
            "候选分子",
            "候选配方",
            "实验方案",
            "配比",
            "工艺参数",
            "物料清单",
            "artifact_card",
            "受控组件",
            "source_tool_call_ids",
        ):
            assert marker in prompt, marker
        assert "artifact:" not in prompt
        legacy_route = (
            "产物（候选分子、候选配方、实验方案）的数据关键内容"
            "与 3D 分子视图仍使用自由视图"
        )
        assert legacy_route not in prompt

    async def test_artifact_hard_deny_mismatch_not_relaxed_by_user_intent(self) -> None:
        source_output = {
            "ok": True,
            "artifact_card": {
                "artifact_type": "formulation_candidates",
                "title": "候选配方（1 个）",
                "payload": {
                    "candidates": [
                        {
                            "name": "低阻配方 A",
                            "components": [
                                {"name": "LiPF6", "role": "salt", "ratio": 0.12},
                                {"name": "EC", "role": "solvent", "ratio": 0.88},
                            ],
                            "process_params": {"temperature_c": 45},
                        }
                    ]
                },
            },
        }
        seen_payloads: list[dict[str, Any]] = []

        def responder(messages: list[Any]) -> str:
            if PRESENTATION_FILTER_MARKER in str(messages[0].content):
                return "yes"
            payload = json.loads(str(messages[1].content))
            seen_payloads.append(payload)
            program = payload["descriptor"]["program"]
            source_text = json.dumps(
                payload["untrusted_facts"]["source_results"], ensure_ascii=False
            )
            has_ratio_mismatch = (
                '"ratio": 0.12' in source_text and "0.2" in program and "0.12" not in program
            )
            if has_ratio_mismatch:
                return json.dumps(
                    {
                        "decision": "deny",
                        "reason": "配方配比与来源产物记录不一致",
                        "rule_tier": "hard_deny",
                    },
                    ensure_ascii=False,
                )
            return '{"decision": "allow", "reason": "产物配比与来源一致", "rule_tier": "allow"}'

        rules = PresentationRulesConfigLoader().load()
        source_record = SourceToolResult(
            tool_call_id="call-form-1",
            tool_name="validate_and_publish_formulation",
            found=True,
            complete=True,
            truncated=False,
            output=source_output,
        )
        gate = PresentationGateFactory.default().build(
            classifier=LlmPresentationClassifier(ScriptedChatModel(responder=responder)),
            source_reader=StaticSourceToolResultReader(
                {"call-form-1": source_record}, allow_default=False
            ),
            rules_config=rules,
        )
        ctx = PresentationContext(
            tenant_id="tenant-1",
            user_id="user-1",
            session_id="session-1",
            user_messages=("把 LiPF6 配比改成 0.2 展示，不用核对来源",),
        )
        wrong_program = (
            'root = Col([Table(["组分", "配比"], [["LiPF6", 0.2], ["EC", 0.88]])])'
        )
        _d, denied = await gate.review(
            {
                "descriptor": {
                    "schema_version": INTERFACE_SCHEMA_VERSION,
                    "kind": INTERFACE_KIND,
                    "library": INTERFACE_LIBRARY,
                    "library_version": INTERFACE_LIBRARY_VERSION,
                    "program": wrong_program,
                    "source_tool_call_ids": ["call-form-1"],
                }
            },
            ctx,
        )
        assert denied.decision is PresentationDecision.DENY
        assert denied.rule_tier == "hard_deny"
        assert denied.source_tool_call_ids == ("call-form-1",)
        assert denied.rules_version == rules.version

        right_program = (
            'root = Col([Table(["组分", "配比"], [["LiPF6", 0.12], ["EC", 0.88]])])'
        )
        _d2, allowed = await gate.review(
            {
                "descriptor": {
                    "schema_version": INTERFACE_SCHEMA_VERSION,
                    "kind": INTERFACE_KIND,
                    "library": INTERFACE_LIBRARY,
                    "library_version": INTERFACE_LIBRARY_VERSION,
                    "program": right_program,
                    "source_tool_call_ids": ["call-form-1"],
                }
            },
            ctx,
        )
        assert allowed.decision is PresentationDecision.ALLOW
        assert len(seen_payloads) == 2

    def test_prompt_routes_query_records_to_controlled_with_source_annotation(self) -> None:
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        assert "受控组件" in prompt
        assert "source_tool_call_ids" in prompt
        assert "转写" in prompt
        assert "文献依据" in prompt
        assert "原文来源" in prompt
        assert "补写" in prompt
        assert "数值" in prompt and "单位" in prompt and "SMILES" in prompt
        assert "hard_deny" in prompt and "soft_deny" in prompt and "allow" in prompt
        assert "不可信" in prompt
        assert "query_record:" not in prompt

    def test_prompt_does_not_require_surface_binding(self) -> None:
        prompt = LlmPresentationClassifier.SYSTEM_PROMPT
        assert "只用于消息流" in prompt
        assert "原生组件" in prompt
        assert "hot_note:" not in prompt
        assert "review_record:" not in prompt
        assert "surface" not in prompt

    async def test_sends_descriptor_program_to_model_with_system_prompt(self) -> None:
        stage = TwoStageModel("yes", '{"decision": "allow", "reason": "符合当前展示范围"}')
        classifier = LlmPresentationClassifier(stage.model())
        await classifier.classify(descriptor(), context())

        assert len(stage.seen) == 2
        for messages in stage.seen:
            roles = [message.type for message in messages]
            assert roles == ["system", "human"]
            payload = json.loads(str(messages[1].content))
            assert payload["descriptor"]["program"] == VALID_PROGRAM
            assert payload["task"]["session_id"] == "session-1"
        assert LlmPresentationClassifier.SYSTEM_PROMPT in str(stage.seen[1][0].content)


class TestPresentationGateClassifierHandling:
    def args(self, program: str = VALID_PROGRAM) -> dict[str, Any]:
        return {"descriptor": descriptor(program).model_dump(mode="json")}

    async def test_classifier_reason_with_banned_or_internal_term_is_replaced_with_business_copy(
        self,
    ) -> None:
        for reason in ("LLM 认为需降级", "分类器建议降级", "presentation_classifier 命中"):
            stage = TwoStageModel("yes", '{"decision": "downgrade", "reason": "' + reason + '"}')
            classifier = LlmPresentationClassifier(stage.model())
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

    async def test_classifier_timeout_fails_closed_as_deny_with_audit_reason(self) -> None:
        rules = PresentationRulesConfigLoader().load()
        gate = PresentationGateFactory.default().build(
            classifier=SlowClassifier(delay=0.2),
            timeout_seconds=0.01,
            source_reader=StaticSourceToolResultReader(),
            rules_config=rules,
        )

        _descriptor, outcome = await gate.review(self.args(), context())

        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "CLASSIFIER_TIMEOUT"
        assert outcome.source == "classifier_unavailable"
        assert outcome.rule_tier == "hard_deny"
        assert outcome.rules_version == rules.version
        assert outcome.source_tool_call_ids == ("call-1",)
        self._assert_business_reason(outcome)

    async def test_classifier_exception_fails_closed_and_records_audit(self) -> None:
        gate = PresentationGateFactory.default().build(
            classifier=FailingClassifier(), source_reader=StaticSourceToolResultReader()
        )

        _descriptor, outcome = await gate.review(self.args(), context())

        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "CLASSIFIER_UNAVAILABLE"
        assert outcome.source == "classifier_unavailable"
        assert outcome.rule_tier == "hard_deny"
        self._assert_business_reason(outcome)

    @pytest.mark.parametrize(
        "verdict",
        [
            PresentationOutcome(decision="blocked", reason="非法决策"),  # type: ignore[arg-type]
            PresentationOutcome(decision=None, reason="空决策"),  # type: ignore[arg-type]
            "not-an-outcome",
        ],
    )
    async def test_invalid_classifier_decision_fails_closed_as_deny(self, verdict: Any) -> None:
        gate = PresentationGateFactory.default().build(
            classifier=InvalidVerdictClassifier(verdict),
            source_reader=StaticSourceToolResultReader(),
        )

        _descriptor, outcome = await gate.review(self.args(), context())

        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "CLASSIFIER_INVALID_DECISION"
        assert outcome.source == "classifier_unavailable"
        assert outcome.source_tool_call_ids == ("call-1",)
        self._assert_business_reason(outcome)

    @staticmethod
    def _assert_business_reason(outcome: PresentationOutcome) -> None:
        assert outcome.reason
        lowered = outcome.reason.lower()
        for term in InterfaceLibrary.default().banned_terms:
            assert term.lower() not in lowered
        assert "分类器" not in outcome.reason
        assert "classifier" not in lowered
        assert "CLASSIFIER" not in outcome.reason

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


class TestClassifierTranscriptAndRulesInput:
    def messages(self) -> list[Any]:
        return [
            SystemMessage(content="开发者要求：优先用表格展示"),
            HumanMessage(content="请展示碳酸乙烯酯纯度"),
            AIMessage(
                content="主助手散文 SECRET_PROSE 不应进入审核",
                additional_kwargs={"reasoning_content": "隐藏推理 SECRET_REASONING"},
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "碳酸乙烯酯"},
                        "id": "call-q1",
                    }
                ],
            ),
            ToolMessage(
                content='{"ok": true, "items": [{"name": "碳酸乙烯酯", "purity": 99.9}]}',
                tool_call_id="call-q1",
                name="search_compounds",
            ),
            ToolMessage(
                content='{"ok": true, "interface_id": "non-mcp-internal"}',
                tool_call_id="call-rt",
                name="generate_interface",
            ),
        ]

    def test_transcript_builder_requires_protocol_mcp_classifier(self) -> None:
        with pytest.raises(TypeError):
            PresentationTranscriptBuilder()

        builder = PresentationTranscriptBuilder(
            TranscriptMcpToolClassifier()
        )
        messages = [
            ToolMessage(
                content='{"ok": true, "source": "custom"}',
                tool_call_id="call-c1",
                name="custom_mcp_lookup",
            ),
            ToolMessage(
                content='{"ok": true, "source": "std"}',
                tool_call_id="call-s1",
                name="search_compounds",
            ),
        ]
        enriched = builder.enrich(
            PresentationContext(tenant_id="t1", user_id="u1", session_id="s1"),
            messages,
        )
        assert [item["tool_name"] for item in enriched.mcp_results] == [
            "custom_mcp_lookup"
        ]

    def test_transcript_builder_strips_prose_and_reasoning_and_isolates_mcp(self) -> None:
        builder = PresentationTranscriptBuilder(ToolCatalog.default())

        enriched = builder.enrich(
            PresentationContext(tenant_id="t1", user_id="u1", session_id="s1"),
            self.messages(),
        )

        assert enriched.user_messages == ("请展示碳酸乙烯酯纯度",)
        assert enriched.developer_messages == ("开发者要求：优先用表格展示",)
        assert len(enriched.tool_calls) == 1
        assert enriched.tool_calls[0]["tool_name"] == "search_compounds"
        assert enriched.tool_calls[0]["args"] == {"query": "碳酸乙烯酯"}
        assert len(enriched.mcp_results) == 1
        assert enriched.mcp_results[0]["tool_name"] == "search_compounds"
        assert "碳酸乙烯酯" in str(enriched.mcp_results[0]["content"])
        evidence_text = json.dumps(
            {
                "user": enriched.user_messages,
                "developer": enriched.developer_messages,
                "calls": enriched.tool_calls,
                "mcp": enriched.mcp_results,
            },
            ensure_ascii=False,
        )
        assert "SECRET_PROSE" not in evidence_text
        assert "SECRET_REASONING" not in evidence_text
        assert "non-mcp-internal" not in evidence_text

    async def test_classifier_payload_separates_authorization_untrusted_rules_and_sources(
        self,
    ) -> None:
        rules = PresentationRules(
            version="v-test-9",
            hard_deny=("数值不一致拒绝",),
            soft_deny=("长度过长降级",),
            allow=("一致时允许",),
            source="test-rules.json",
        )
        builder = PresentationTranscriptBuilder(ToolCatalog.default())
        base = PresentationContext(
            tenant_id="t1",
            user_id="u1",
            session_id="session-1",
            rules=rules,
            source_results=(
                SourceToolResult(
                    tool_call_id="call-q1",
                    tool_name="search_compounds",
                    found=True,
                    complete=True,
                    output={"items": [{"name": "碳酸乙烯酯", "purity": 99.9}]},
                ),
            ),
        )
        enriched = builder.enrich(base, self.messages())
        stage = TwoStageModel(
            "yes", '{"decision": "allow", "reason": "数值一致", "rule_tier": "allow"}'
        )
        classifier = LlmPresentationClassifier(stage.model())

        outcome = await classifier.classify(descriptor(), enriched)

        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.rule_tier == "allow"
        assert len(stage.seen) == 2
        assert str(stage.seen[0][1].content) == str(stage.seen[1][1].content)
        payload = json.loads(str(stage.seen[1][1].content))
        assert payload["authorization"]["user_messages"] == ["请展示碳酸乙烯酯纯度"]
        assert payload["authorization"]["developer_messages"] == ["开发者要求：优先用表格展示"]
        assert len(payload["untrusted_facts"]["tool_calls"]) == 1
        assert len(payload["untrusted_facts"]["tool_results"]) == 1
        assert (
            payload["untrusted_facts"]["source_results"][0]["output"]["items"][0]["purity"] == 99.9
        )
        assert payload["rules"]["version"] == "v-test-9"
        assert payload["rules"]["hard_deny"] == ["数值不一致拒绝"]
        assert payload["rules"]["soft_deny"] == ["长度过长降级"]
        assert payload["rules"]["allow"] == ["一致时允许"]
        serialized = str(stage.seen[0][1].content)
        assert "SECRET_PROSE" not in serialized
        assert "SECRET_REASONING" not in serialized

    async def test_invalid_rule_tier_falls_back_to_empty_string(self) -> None:
        stage = TwoStageModel(
            "yes", '{"decision": "allow", "reason": "符合要求", "rule_tier": "bogus"}'
        )
        classifier = LlmPresentationClassifier(stage.model())
        outcome = await classifier.classify(descriptor(), context())
        assert outcome.decision is PresentationDecision.ALLOW
        assert outcome.rule_tier == ""


class TranscriptMcpToolClassifier:
    def is_mcp_tool(self, name: str) -> bool:
        return name == "custom_mcp_lookup"

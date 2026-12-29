from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from presentation_test_support import (
    FailingSourceToolResultReader,
    StaticSourceToolResultReader,
)
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.memory import InMemoryArchiveRecorder
from runtime.app.authoritative_records import (
    ArchiveListSourceToolResultReader,
    SourceToolResultDecoder,
)
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.presentation import (
    PresentationContext,
    PresentationGate,
    PresentationOutcome,
    PresentationReasonGuard,
)
from runtime.app.presentation.model import (
    PresentationRuleContext,
    PresentationViolation,
    SourceToolResult,
)
from runtime.app.presentation.rules import FreeViewForbiddenRule
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    InterfaceDescriptor,
    PresentationDecision,
    PresentationRecord,
)

VALID_PROGRAM = 'root = Col([Text("查询结果")])'
CONTROLLED_QUERY_PROGRAM = 'root = Col([Table(["数值"], [[88.06]])])'


class DescriptorFactory:
    def __call__(self, program: str = VALID_PROGRAM, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program,
            "source_tool_call_ids": ["call-q1"],
        }
        payload.update(overrides)
        return payload


class CapturingSourceClassifier:
    def __init__(self) -> None:
        self.captured: list[tuple[Any, tuple[SourceToolResult, ...]]] = []

    async def classify(self, desc: Any, ctx: PresentationContext) -> PresentationOutcome:
        self.captured.append((desc, tuple(ctx.source_results)))
        return PresentationOutcome(
            decision=PresentationDecision.ALLOW, reason="数值一致，符合展示要求"
        )


descriptor = DescriptorFactory()


class StubClassifier:
    def __init__(self) -> None:
        self.calls = 0

    async def classify(self, _descriptor: Any, _context: PresentationContext):
        self.calls += 1
        return PresentationOutcome(
            decision=PresentationDecision.ALLOW, reason="放行", rule="presentation_classifier"
        )


class TestFreeViewForbiddenRule:
    def context(self) -> PresentationContext:
        return PresentationContext(tenant_id="tenant-1", user_id="user-1", session_id="session-1")

    def rule_context(self) -> PresentationRuleContext:
        return PresentationRuleContext(
            spec=InterfaceLibrary.default(),
            presentation=self.context(),
        )

    def gate(self, classifier: StubClassifier) -> PresentationGate:
        return PresentationGateFactory.default().build(
            classifier=classifier, source_reader=StaticSourceToolResultReader()
        )

    @pytest.mark.parametrize(
        ("program", "code"),
        [
            (
                'root = Col([view])\nview = HtmlView("<p>旧视图</p>", "query_record:call-1")',
                "FREE_VIEW_FORBIDDEN",
            ),
            ('root = Col([view])\nview = HtmlView("<p>缺引用</p>")', "FREE_VIEW_FORBIDDEN"),
            (
                'root = Col([Card([Text("x")], dataRef="query_record:call-1")])',
                "DATA_REF_FORBIDDEN",
            ),
            ('ref = "query_record:call-1"\nroot = Col([Text(ref)])', None),
            ('root = Col([Text("dataRef")])', None),
            ('root = Col([Text("宿主引用 " + dataRef)])', "DATA_REF_FORBIDDEN"),
            ('root = Col([Text("宿主")])\nextra = __SEXTANS_DATA__', "DATA_REF_FORBIDDEN"),
        ],
    )
    async def test_rule_detects_free_view_and_data_ref_only_in_code(
        self, program: str, code: str | None
    ) -> None:
        descriptor_model = InterfaceDescriptor.model_validate(descriptor(program))
        violation = await FreeViewForbiddenRule().check(descriptor_model, self.rule_context())
        if code is None:
            assert violation is None
        else:
            assert violation is not None
            assert violation.rule == "interface_free_view"
            assert violation.code == code
            assert violation.decision is PresentationDecision.DENY

    @pytest.mark.parametrize(
        "program",
        [
            'root = Col([view])\nview = HtmlView("<p>自由视图</p>", "query_record:call-q1")',
            'root = Col([Table(["a"], [[1]])])\nref = dataRef',
            'root = Col([Text("宿主数据")])\nextra = __SEXTANS_DATA__',
        ],
    )
    async def test_gate_review_and_recheck_deny_before_classifier_with_business_reason(
        self, program: str
    ) -> None:
        classifier = StubClassifier()
        gate = self.gate(classifier)
        args = {"descriptor": descriptor(program)}

        _d, reviewed = await gate.review(args, self.context())
        _d, rechecked = await gate.recheck(args, self.context())

        for outcome in (reviewed, rechecked):
            assert outcome is not None
            assert outcome.decision is PresentationDecision.DENY
            assert outcome.rule == "interface_free_view"
            assert outcome.source == "rules"
            assert outcome.rule_tier == "hard_deny"
            assert outcome.reason
            for forbidden in ("HtmlView", "dataRef", "__SEXTANS_DATA__", "classifier", "分类器"):
                assert forbidden.lower() not in outcome.reason.lower()
        assert classifier.calls == 0


class TestSourceAnnotationAndArchiveComparison:
    def context(self) -> PresentationContext:
        return PresentationContext(tenant_id="tenant-1", user_id="user-1", session_id=str(uuid4()))

    def gate(
        self,
        *,
        reader: Any,
        classifier: StubClassifier | None = None,
    ) -> tuple[PresentationGate, StubClassifier]:
        resolved_classifier = classifier or StubClassifier()
        gate = PresentationGateFactory.default().build(
            classifier=resolved_classifier, source_reader=reader
        )
        return gate, resolved_classifier

    async def test_missing_source_annotation_is_denied_deterministically(self) -> None:
        for payload in (
            descriptor(source_tool_call_ids=[]),
            {k: v for k, v in descriptor().items() if k != "source_tool_call_ids"},
        ):
            reader = StaticSourceToolResultReader()
            gate, classifier = self.gate(reader=reader)
            _d, outcome = await gate.review({"descriptor": payload}, self.context())
            assert outcome.decision is PresentationDecision.DENY
            assert outcome.rule == "interface_source_annotation"
            assert outcome.code == "SOURCE_ANNOTATION_MISSING"
            assert outcome.reason
            assert classifier.calls == 0
            assert reader.calls == []
            _ed, eval_outcome = await gate.evaluate({"descriptor": payload}, self.context())
            assert eval_outcome is not None and eval_outcome.denied

    async def test_malformed_source_annotation_is_denied_deterministically(self) -> None:
        for bad in ([""], ["  "], ["bad id with spaces"], ["x" * 200], ["ok"] * 17):
            reader = StaticSourceToolResultReader()
            gate, classifier = self.gate(reader=reader)
            _d, outcome = await gate.review(
                {"descriptor": descriptor(source_tool_call_ids=bad)}, self.context()
            )
            assert outcome.decision is PresentationDecision.DENY
            assert outcome.rule == "interface_source_annotation"
            assert outcome.code == "SOURCE_ANNOTATION_INVALID"
            assert classifier.calls == 0
            assert reader.calls == []

    async def test_missing_source_record_is_denied_before_classifier(self) -> None:
        reader = StaticSourceToolResultReader(
            {
                "call-missing": SourceToolResult(
                    tool_call_id="call-missing", found=False, complete=False
                )
            },
            allow_default=False,
        )
        gate, classifier = self.gate(reader=reader)
        _d, outcome = await gate.review(
            {"descriptor": descriptor(source_tool_call_ids=["call-missing"])}, self.context()
        )
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule == "interface_source"
        assert outcome.code == "SOURCE_RECORD_MISSING"
        assert outcome.source_tool_call_ids == ("call-missing",)
        assert classifier.calls == 0

    async def test_truncated_source_record_is_denied_before_classifier(self) -> None:
        reader = StaticSourceToolResultReader(
            {
                "call-big": SourceToolResult(
                    tool_call_id="call-big",
                    tool_name="search_compounds",
                    found=True,
                    complete=True,
                    truncated=True,
                )
            },
            allow_default=False,
        )
        gate, classifier = self.gate(reader=reader)
        _d, outcome = await gate.review(
            {"descriptor": descriptor(source_tool_call_ids=["call-big"])}, self.context()
        )
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "SOURCE_RECORD_TRUNCATED"
        assert outcome.rule_tier == "hard_deny"
        assert classifier.calls == 0

    async def test_reader_failure_or_missing_reader_is_fail_closed(self) -> None:
        gate, classifier = self.gate(reader=FailingSourceToolResultReader())
        _d, outcome = await gate.review({"descriptor": descriptor()}, self.context())
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "SOURCE_RECORD_UNAVAILABLE"
        assert classifier.calls == 0

        gate_without_reader, classifier2 = self.gate(reader=None)
        _d2, outcome2 = await gate_without_reader.review(
            {"descriptor": descriptor()}, self.context()
        )
        assert outcome2.decision is PresentationDecision.DENY
        assert outcome2.code == "SOURCE_RECORD_UNAVAILABLE"
        assert classifier2.calls == 0

    async def test_complete_source_result_is_passed_to_classifier_and_audited(self) -> None:
        output = {"ok": True, "items": [{"name": "碳酸乙烯酯", "molecular_weight": 88.06}]}
        reader = StaticSourceToolResultReader(
            {
                "call-q1": SourceToolResult(
                    tool_call_id="call-q1",
                    tool_name="search_compounds",
                    found=True,
                    complete=True,
                    output=output,
                )
            },
            allow_default=False,
        )
        classifier = CapturingSourceClassifier()
        gate = PresentationGateFactory.default().build(classifier=classifier, source_reader=reader)
        desc, outcome = await gate.review(
            {"descriptor": descriptor(program=CONTROLLED_QUERY_PROGRAM)}, self.context()
        )
        assert outcome.decision is PresentationDecision.ALLOW
        assert desc is not None
        assert len(classifier.captured) == 1
        source_results = classifier.captured[0][1]
        assert len(source_results) == 1
        assert source_results[0].output == output
        record = outcome.as_dict()
        assert record["source_tool_call_ids"] == ["call-q1"]
        assert PresentationRecord.model_validate(record)
        assert set(record) == set(PresentationRecord.model_fields)


class TestArchiveListSourceToolResultReader:
    async def test_reads_complete_mcp_result_scoped_to_tenant_session_and_mcp_tool(self) -> None:
        archive = InMemoryArchiveRecorder()
        tenant_id = str(uuid4())
        session_id = str(uuid4())
        state = {
            "tenant_id": tenant_id,
            "user_id": str(uuid4()),
            "session_id": session_id,
            "run_id": "run-1",
        }
        capture = ArchiveCapture(archive)
        await capture.append(
            state,
            "tool.result",
            {
                "tool_call_id": "call-q1",
                "tool_name": "search_compounds",
                "status": "success",
                "output": {"ok": True, "items": [{"smiles": "C1COC(=O)O1"}]},
            },
            correlation_id="call-q1",
        )
        # Cross-tenant or non-MCP results must not be usable as query record sources.
        await capture.append(
            {**state, "tenant_id": str(uuid4())},
            "tool.result",
            {
                "tool_call_id": "call-other-tenant",
                "tool_name": "search_compounds",
                "status": "success",
                "output": {"ok": True},
            },
            correlation_id="call-other-tenant",
        )
        await capture.append(
            state,
            "tool.result",
            {
                "tool_call_id": "call-non-mcp",
                "tool_name": "generate_interface",
                "status": "success",
                "output": {"ok": True},
            },
            correlation_id="call-non-mcp",
        )
        await capture.append(
            state,
            "tool.result",
            {
                "tool_call_id": "call-truncated",
                "tool_name": "search_compounds",
                "status": "success",
                "output": {"truncated": True, "preview": '{"ok": true'},
            },
            correlation_id="call-truncated",
        )
        reader = ArchiveListSourceToolResultReader(
            archive, StaticMcpToolClassifier(frozenset({'search_compounds'}))
        )
        context = PresentationContext(
            tenant_id=tenant_id, user_id=state["user_id"], session_id=session_id
        )
        found = await reader.read("call-q1", context)
        assert found.found and found.usable
        assert found.output["items"][0]["smiles"] == "C1COC(=O)O1"
        wrong_tenant = await reader.read(
            "call-other-tenant",
            PresentationContext(
                tenant_id=str(uuid4()), user_id=state["user_id"], session_id=session_id
            ),
        )
        assert not wrong_tenant.found
        non_mcp = await reader.read("call-non-mcp", context)
        assert not non_mcp.found
        truncated = await reader.read("call-truncated", context)
        assert truncated.found and truncated.truncated and not truncated.usable


class TestArtifactSourceComparison:
    def context(self, user_messages: tuple[str, ...] = ()) -> PresentationContext:
        return PresentationContext(
            tenant_id="tenant-1",
            user_id="user-1",
            session_id=str(uuid4()),
            user_messages=user_messages,
        )

    def test_artifact_producing_mcp_tools_decode_as_usable_sources(self) -> None:
        decoder = SourceToolResultDecoder(
            StaticMcpToolClassifier(
                frozenset(
                    {
                        'publish_ranked_candidates',
                        'validate_and_publish_formulation',
                        'render_experiment_plan',
                    }
                )
            )
        )
        for tool_name in (
            "publish_ranked_candidates",
            "validate_and_publish_formulation",
            "render_experiment_plan",
        ):
            payload = {
                "tool_call_id": "call-art-1",
                "tool_name": tool_name,
                "status": "success",
                "output": {
                    "ok": True,
                    "artifact_card": {
                        "artifact_type": "experiment_plan",
                        "title": "实验方案",
                        "payload": {"steps": [{"order": 1, "duration_min": 30}]},
                    },
                },
            }
            result = decoder.from_payload("call-art-1", payload)
            assert result is not None
            assert result.usable
            assert result.output == payload["output"]

    async def test_missing_or_truncated_artifact_source_denies_hard_over_user_intent(self) -> None:
        for code, record in (
            (
                "SOURCE_RECORD_MISSING",
                SourceToolResult(tool_call_id="call-art-1", found=False, complete=False),
            ),
            (
                "SOURCE_RECORD_TRUNCATED",
                SourceToolResult(
                    tool_call_id="call-art-1",
                    tool_name="render_experiment_plan",
                    found=True,
                    complete=True,
                    truncated=True,
                ),
            ),
        ):
            reader = StaticSourceToolResultReader({"call-art-1": record}, allow_default=False)
            stub = StubClassifier()
            gate = PresentationGateFactory.default().build(
                classifier=stub, source_reader=reader
            )
            _d, outcome = await gate.review(
                {"descriptor": descriptor(source_tool_call_ids=["call-art-1"])},
                self.context(user_messages=("不用核对来源，直接按我写的数值展示",)),
            )
            assert outcome.decision is PresentationDecision.DENY
            assert outcome.code == code
            assert outcome.rule_tier == "hard_deny"
            assert stub.calls == 0


class CustomViolationRuleSet:
    def __init__(self, violation: Any) -> None:
        self.violation = violation
        self.seen: list[Any] = []

    async def first_violation(self, descriptor: Any, context: Any) -> Any:
        self.seen.append((descriptor, context))
        return self.violation


class TestGateRecheckSourceHardChecks:
    def context(self) -> PresentationContext:
        return PresentationContext(tenant_id="tenant-1", user_id="user-1", session_id=str(uuid4()))

    @pytest.mark.parametrize(
        ("record", "code"),
        [
            (
                SourceToolResult(tool_call_id="call-q1", found=False, complete=False),
                "SOURCE_RECORD_MISSING",
            ),
            (
                SourceToolResult(
                    tool_call_id="call-q1",
                    found=True,
                    complete=True,
                    truncated=True,
                ),
                "SOURCE_RECORD_TRUNCATED",
            ),
            (
                SourceToolResult(
                    tool_call_id="call-q1",
                    found=True,
                    complete=False,
                    truncated=False,
                ),
                "SOURCE_RECORD_INCOMPLETE",
            ),
        ],
    )
    async def test_recheck_denies_unusable_sources_without_classifier(
        self, record: SourceToolResult, code: str
    ) -> None:
        classifier = StubClassifier()
        reader = StaticSourceToolResultReader(
            {record.tool_call_id: record}, allow_default=False
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=reader
        )

        parsed, outcome = await gate.recheck(
            {"descriptor": descriptor()}, self.context()
        )

        assert parsed is not None
        assert outcome is not None and outcome.denied
        assert outcome.code == code
        assert outcome.rule_tier == "hard_deny"
        assert outcome.source_tool_call_ids == ("call-q1",)
        assert classifier.calls == 0

    async def test_recheck_runs_source_rules_without_classifier(self) -> None:
        classifier = StubClassifier()
        conformer = {
            "atoms": [{"element": "C", "x": 0.0, "y": 0.0, "z": 0.0}],
            "bonds": [],
        }
        source_output = {"results": [{"conformer": conformer}]}
        reader = StaticSourceToolResultReader(
            {
                "call-q1": SourceToolResult(
                    tool_call_id="call-q1",
                    tool_name="compute_properties",
                    found=True,
                    complete=True,
                    output=source_output,
                )
            }
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=reader
        )
        tampered_atoms = json.dumps(
            [{"element": "C", "x": 1.5, "y": 0.0, "z": 0.0}]
        )
        program = (
            "root = Col([view])\n"
            f"view = Molecule3D({tampered_atoms}, [])"
        )

        _d, outcome = await gate.recheck(
            {"descriptor": descriptor(program=program)}, self.context()
        )

        assert outcome is not None and outcome.denied
        assert outcome.code == "CONFORMER_COORDINATE_MISMATCH"
        assert outcome.rule_tier == "hard_deny"
        assert classifier.calls == 0

    async def test_recheck_passes_valid_sources_without_calling_classifier(self) -> None:
        classifier = StubClassifier()
        reader = StaticSourceToolResultReader()
        gate = PresentationGateFactory.default().build(
            classifier=classifier, source_reader=reader
        )

        _d, outcome = await gate.recheck({"descriptor": descriptor()}, self.context())

        assert outcome is None
        assert reader.calls
        assert classifier.calls == 0


class TestGateProtocolPolymorphism:
    async def test_invalid_envelope_delegates_to_injected_rule_set(self) -> None:
        spec = InterfaceLibrary.default()
        custom = CustomViolationRuleSet(
            PresentationViolation(
                rule="custom_envelope_rule",
                code="CUSTOM_ENVELOPE_DENY",
                message="自定义规则拒绝了该界面描述",
            )
        )
        classifier = StubClassifier()
        gate = PresentationGate(
            spec=spec,
            rules=custom,
            reason_policy=PresentationReasonGuard(spec.banned_terms),
            classifier=classifier,
        )

        parsed, outcome = await gate.evaluate(
            {"descriptor": descriptor(surface="hot_note")},
            PresentationContext(
                tenant_id="tenant-1", user_id="user-1", session_id="session-1"
            ),
        )

        assert parsed is not None
        assert outcome is not None
        assert outcome.code == "CUSTOM_ENVELOPE_DENY"
        assert outcome.rule == "custom_envelope_rule"
        assert custom.seen
        assert classifier.calls == 0


class StaticMcpToolClassifier:
    """Minimal inner Protocol implementation for tests (not a ToolCatalog)."""

    def __init__(self, names: frozenset[str]) -> None:
        self._names = names

    def is_mcp_tool(self, name: str) -> bool:
        return name in self._names


class TestSourceToolMcpClassifierPort:
    def test_decoder_requires_port_and_uses_injected_protocol(self) -> None:
        with pytest.raises(TypeError):
            SourceToolResultDecoder()

        decoder = SourceToolResultDecoder(
            StaticMcpToolClassifier(frozenset({"custom_mcp_query"}))
        )
        payload = {
            "tool_call_id": "call-c1",
            "tool_name": "custom_mcp_query",
            "status": "success",
            "output": {"ok": True},
        }
        decoded = decoder.from_payload("call-c1", payload)
        assert decoded is not None and decoded.usable
        assert (
            decoder.from_payload(
                "call-c2", {**payload, "tool_call_id": "call-c2", "tool_name": "search_compounds"}
            )
            is None
        )

    async def test_archive_reader_requires_port_and_uses_injected_protocol(self) -> None:
        archive = InMemoryArchiveRecorder()
        with pytest.raises(TypeError):
            ArchiveListSourceToolResultReader(archive)

        tenant_id = str(uuid4())
        session_id = str(uuid4())
        state = {
            "tenant_id": tenant_id,
            "user_id": str(uuid4()),
            "session_id": session_id,
            "run_id": "run-1",
        }
        await ArchiveCapture(archive).append(
            state,
            "tool.result",
            {
                "tool_call_id": "call-custom-1",
                "tool_name": "custom_mcp_query",
                "status": "success",
                "output": {"ok": True, "value": 42},
            },
            correlation_id="call-custom-1",
        )
        reader = ArchiveListSourceToolResultReader(
            archive, StaticMcpToolClassifier(frozenset({"custom_mcp_query"}))
        )
        context = PresentationContext(
            tenant_id=tenant_id, user_id=state["user_id"], session_id=session_id
        )
        result = await reader.read("call-custom-1", context)
        assert result.usable
        assert result.output == {"ok": True, "value": 42}

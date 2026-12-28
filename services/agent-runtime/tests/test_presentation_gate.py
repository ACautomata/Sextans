from __future__ import annotations

from typing import Any
from uuid import uuid4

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
from runtime.app.presentation import (
    DataReference,
    PresentationContext,
    PresentationGate,
    PresentationOutcome,
)
from runtime.app.presentation.model import SourceToolResult
from runtime.app.presentation.rules import AuthoritativeDataRule
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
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


class FakeReferenceExtractor:
    def __init__(self, references: tuple[DataReference, ...]) -> None:
        self._references = references
        self.calls: list[str] = []

    def extract(self, _descriptor: Any) -> tuple[DataReference, ...]:
        self.calls.append("extract")
        return self._references


class FakeAuthoritativeRecords:
    def __init__(self, known: set[str]) -> None:
        self._known = known
        self.calls: list[tuple[DataReference, PresentationContext]] = []

    async def exists(self, reference: DataReference, context: PresentationContext) -> bool:
        self.calls.append((reference, context))
        return reference.canonical in self._known


class FailingAuthoritativeRecords:
    def __init__(self) -> None:
        self.calls: list[tuple[DataReference, PresentationContext]] = []

    async def exists(self, reference: DataReference, context: PresentationContext) -> bool:
        self.calls.append((reference, context))
        raise PermissionError("permission denied for table tool_call")


class StubClassifier:
    def __init__(self) -> None:
        self.calls = 0

    async def classify(self, _descriptor: Any, _context: PresentationContext):
        self.calls += 1
        return PresentationOutcome(
            decision=PresentationDecision.ALLOW, reason="放行", rule="presentation_classifier"
        )


class TestAuthoritativeDataRule:
    def context(self) -> PresentationContext:
        return PresentationContext(tenant_id="tenant-1", user_id="user-1", session_id="session-1")

    def gate(
        self,
        *,
        references: tuple[DataReference, ...],
        known: set[str] | None = None,
        classifier: Any = None,
    ) -> tuple[PresentationGate, FakeAuthoritativeRecords | None]:
        extractor = FakeReferenceExtractor(references)
        records = FakeAuthoritativeRecords(known) if known is not None else None
        rule = AuthoritativeDataRule(extractor, records)
        gate = PresentationGateFactory.default().build(
            classifier=classifier, data_rule=rule, source_reader=StaticSourceToolResultReader()
        )
        return gate, records

    async def test_reference_present_in_task_authoritative_records_allows(self) -> None:
        reference = DataReference(kind="query", record_id="q-1")
        classifier = StubClassifier()
        gate, records = self.gate(
            references=(reference,), known={"query:q-1"}, classifier=classifier
        )

        _descriptor, outcome = await gate.review({"descriptor": descriptor()}, self.context())

        assert outcome.decision is PresentationDecision.ALLOW
        assert records is not None
        assert [item.canonical for item, _ctx in records.calls] == ["query:q-1"]
        assert classifier.calls == 1

    async def test_missing_reference_is_denied_before_classifier(self) -> None:
        reference = DataReference(kind="query", record_id="q-missing")
        classifier = StubClassifier()
        gate, _records = self.gate(
            references=(reference,), known={"query:q-1"}, classifier=classifier
        )

        _descriptor, outcome = await gate.review({"descriptor": descriptor()}, self.context())

        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule == "authoritative_data"
        assert outcome.code == "AUTHORITATIVE_DATA_NOT_FOUND"
        assert outcome.reason
        assert classifier.calls == 0

    async def test_unverifiable_reference_is_denied_when_no_record_port_is_configured(self) -> None:
        reference = DataReference(kind="artifact", record_id="a-1")
        gate, records = self.gate(references=(reference,))

        _descriptor, outcome = await gate.review({"descriptor": descriptor()}, self.context())

        assert records is None
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule == "authoritative_data"
        assert outcome.code == "AUTHORITATIVE_DATA_UNAVAILABLE"

    async def test_failing_lookup_degrades_to_unavailable_instead_of_raising(self) -> None:
        reference = DataReference(kind="query_record", record_id="q-1")
        extractor = FakeReferenceExtractor((reference,))
        records = FailingAuthoritativeRecords()
        classifier = StubClassifier()
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            data_rule=AuthoritativeDataRule(extractor, records),
            source_reader=StaticSourceToolResultReader(),
        )

        _descriptor, outcome = await gate.review({"descriptor": descriptor()}, self.context())

        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule == "authoritative_data"
        assert outcome.code == "AUTHORITATIVE_DATA_UNAVAILABLE"
        assert outcome.reason == "暂无法核实界面引用的数据是否属于当前研发任务"
        assert len(records.calls) == 1
        assert classifier.calls == 0

    async def test_malformed_reference_is_denied(self) -> None:
        reference = DataReference(kind="query", record_id="  ")
        gate, _records = self.gate(references=(reference,), known={"query:q-1"})

        _descriptor, outcome = await gate.review({"descriptor": descriptor()}, self.context())

        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "INVALID_DATA_REFERENCE"

    async def test_without_data_references_the_rule_is_a_no_op(self) -> None:
        gate, records = self.gate(references=(), known=set())

        _descriptor, outcome = await gate.review({"descriptor": descriptor()}, self.context())

        assert outcome.decision is PresentationDecision.ALLOW
        assert records is not None
        assert records.calls == []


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
        audit = outcome.audit_dict()
        assert audit["source_tool_call_ids"] == ["call-q1"]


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
        reader = ArchiveListSourceToolResultReader(archive)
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
        decoder = SourceToolResultDecoder()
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

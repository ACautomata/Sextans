from __future__ import annotations

from typing import Any

from runtime.app.presentation import (
    DataReference,
    PresentationContext,
    PresentationGate,
    PresentationOutcome,
)
from runtime.app.presentation.rules import AuthoritativeDataRule
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    PresentationDecision,
)

VALID_PROGRAM = 'root = Col([Text("查询结果")])'


class DescriptorFactory:
    def __call__(self, program: str = VALID_PROGRAM) -> dict[str, Any]:
        return {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program,
        }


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

    async def exists(
        self, reference: DataReference, context: PresentationContext
    ) -> bool:
        self.calls.append((reference, context))
        return reference.canonical in self._known


class FailingAuthoritativeRecords:
    def __init__(self) -> None:
        self.calls: list[tuple[DataReference, PresentationContext]] = []

    async def exists(
        self, reference: DataReference, context: PresentationContext
    ) -> bool:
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
        return PresentationContext(
            tenant_id="tenant-1", user_id="user-1", session_id="session-1"
        )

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
        gate = PresentationGateFactory.default().build(classifier=classifier, data_rule=rule)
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

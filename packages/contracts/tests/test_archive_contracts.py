from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError
from sextans.contracts.memory import (
    ArchiveReadInput,
    ArchiveRecordHit,
    ArchiveSearchInput,
    ArchiveSearchOutput,
    ArchiveWindowInput,
)


class TestArchiveContracts:
    def test_hit_carries_provenance_and_untrusted_defaults(self) -> None:
        hit = ArchiveRecordHit(
            record_id=uuid4(),
            sequence=3,
            kind="tool.result",
            snippet="低温电解液片段",
            truncated=False,
        )
        dumped = hit.model_dump(mode="json")
        assert dumped["provenance"] == "raw_fact"
        assert dumped["untrusted"] is True
        with pytest.raises(ValidationError):
            ArchiveRecordHit(
                record_id=uuid4(),
                sequence=1,
                kind="tool.result",
                snippet="x",
                truncated=False,
                untrusted=False,
            )

    def test_inputs_enforce_row_and_byte_bounds(self) -> None:
        session_id = uuid4()
        search = ArchiveSearchInput(session_id=session_id, query="低温")
        assert search.row_limit <= 100 and search.byte_limit <= 1048576
        with pytest.raises(ValidationError):
            ArchiveSearchInput(session_id=session_id, query="")
        with pytest.raises(ValidationError):
            ArchiveSearchInput(session_id=session_id, query="低温", row_limit=0)
        with pytest.raises(ValidationError):
            ArchiveSearchInput(session_id=session_id, query="低温", row_limit=101)
        with pytest.raises(ValidationError):
            ArchiveSearchInput(session_id=session_id, query="低温", byte_limit=9999999)
        with pytest.raises(ValidationError):
            ArchiveReadInput(session_id=session_id, record_id=uuid4(), byte_limit=99999999)
        with pytest.raises(ValidationError):
            ArchiveWindowInput(
                session_id=session_id, start_sequence=10, end_sequence=5
            )
        window = ArchiveWindowInput(session_id=session_id, start_sequence=1)
        assert window.row_limit <= 100 and window.byte_limit <= 1048576

    def test_search_output_exposes_session_and_truncation(self) -> None:
        session_id = uuid4()
        hit = ArchiveRecordHit(
            record_id=uuid4(),
            sequence=1,
            kind="message.completed",
            snippet="s",
            truncated=True,
        )
        out = ArchiveSearchOutput(
            session_id=session_id,
            results=[hit],
            row_count=1,
            bytes_returned=len(b"s"),
            truncated=True,
        )
        assert out.provenance == "raw_fact" and out.untrusted is True and out.ok is True

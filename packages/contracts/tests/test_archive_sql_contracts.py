from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    ArchiveSqlQueryInput,
    ArchiveSqlQueryOutput,
)


class TestArchiveSqlContracts:
    def test_input_bounds_and_extra_fields(self) -> None:
        session_id = uuid4()
        default = ArchiveSqlQueryInput(
            session_id=session_id, sql="SELECT kind FROM canonical_archive"
        )
        assert default.row_limit == 100
        assert default.byte_limit <= 1048576
        assert default.timeout_ms <= 5000

        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(session_id=session_id, sql="")
        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(session_id=session_id, sql="SELECT 1", row_limit=0)
        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(session_id=session_id, sql="SELECT 1", row_limit=501)
        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(session_id=session_id, sql="SELECT 1", byte_limit=99)
        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(session_id=session_id, sql="SELECT 1", byte_limit=2_000_000)
        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(session_id=session_id, sql="SELECT 1", timeout_ms=0)
        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(session_id=session_id, sql="SELECT 1", timeout_ms=6000)
        with pytest.raises(ValidationError):
            ArchiveSqlQueryInput(
                session_id=session_id, sql="SELECT 1", tenant_id=str(uuid4())
            )

    def test_output_carries_raw_fact_provenance_and_untrusted_marker(self) -> None:
        out = ArchiveSqlQueryOutput(
            session_id=uuid4(),
            columns=["record_id", "kind"],
            rows=[{"record_id": str(uuid4()), "kind": "tool.result"}],
            row_count=1,
            bytes_returned=64,
            truncated=False,
        )
        assert out.ok is True
        assert out.provenance == "raw_fact"
        assert out.untrusted is True
        with pytest.raises(ValidationError):
            ArchiveSqlQueryOutput(
                session_id=uuid4(),
                columns=[],
                rows=[],
                row_count=0,
                bytes_returned=0,
                truncated=False,
                untrusted=False,
            )
        with pytest.raises(ValidationError):
            ArchiveSqlQueryOutput(
                session_id=uuid4(),
                columns=[],
                rows=[],
                row_count=0,
                bytes_returned=0,
                truncated=False,
                provenance="sql_index",
            )

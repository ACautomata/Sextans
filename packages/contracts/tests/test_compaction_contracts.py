from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError
from sextans.contracts import ManualCompactRequest


class TestManualCompactTargetContract:
    def test_request_has_no_unused_execution_id_override(self) -> None:
        session_id = uuid4()
        with pytest.raises(ValidationError):
            ManualCompactRequest(
                session_id=session_id,
                tenant_id=uuid4(),
                user_id=uuid4(),
                request_id="req-compact-contract",
                execution_id=str(uuid4()),
            )

    def test_target_thread_id_is_main_session_or_teammate_thread(self) -> None:
        session_id = uuid4()
        teammate_id = uuid4()
        main_request = ManualCompactRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            request_id="req-main",
        )
        teammate_request = ManualCompactRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            request_id="req-teammate",
            teammate_id=teammate_id,
        )
        assert main_request.target_thread_id == str(session_id)
        assert teammate_request.target_thread_id == f"teammate:{teammate_id}"

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError
from sextans.contracts import ContextUsageData, SSEEvent, SSEEventType


class TestContextUsageContract:
    def test_event_type_names_context_usage_update(self) -> None:
        assert SSEEventType.CONTEXT_USAGE_UPDATED.value == "context.usage.updated"

    def test_payload_carries_usage_budget_and_compaction_fractions_only(self) -> None:
        data = ContextUsageData(
            tokens=12000,
            input_budget_tokens=24000,
            trigger_fraction=0.7,
            tail_fraction=0.2,
        )

        assert data.model_dump() == {
            "tokens": 12000,
            "input_budget_tokens": 24000,
            "trigger_fraction": 0.7,
            "tail_fraction": 0.2,
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        # L0 记忆预算不作为上下文用量的一部分对外暴露。
        assert not any("memory" in key or "l0" in key for key in data.model_dump())
        event = SSEEvent(
            id="e1",
            type=SSEEventType.CONTEXT_USAGE_UPDATED,
            session_id=str(uuid4()),
            data=data.model_dump(),
            created_at="2026-01-01T00:00:00Z",
        )
        assert event.type is SSEEventType.CONTEXT_USAGE_UPDATED

    def test_payload_rejects_invalid_usage_and_fraction_pairing(self) -> None:
        with pytest.raises(ValidationError):
            ContextUsageData(
                tokens=-1,
                input_budget_tokens=24000,
                trigger_fraction=0.7,
                tail_fraction=0.2,
            )
        with pytest.raises(ValidationError):
            ContextUsageData(
                tokens=10,
                input_budget_tokens=0,
                trigger_fraction=0.7,
                tail_fraction=0.2,
            )
        with pytest.raises(ValidationError):
            ContextUsageData(
                tokens=10,
                input_budget_tokens=24000,
                trigger_fraction=0.2,
                tail_fraction=0.2,
            )

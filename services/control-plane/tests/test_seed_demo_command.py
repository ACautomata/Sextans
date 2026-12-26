from __future__ import annotations

from io import StringIO

import pytest
from adapter.db.session.models import Message as MessageRow
from adapter.db.session.models import Session as SessionRow
from django.core.management import call_command


class TestSeedDemoCommand:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_seed_demo_creates_one_readonly_legacy_stage_fixture_idempotently(self) -> None:
        call_command("seed_demo", stdout=StringIO())
        call_command("seed_demo", stdout=StringIO())

        legacy = SessionRow.objects.using("session").filter(kind="legacy_stage")
        assert legacy.count() == 1
        session = legacy.get()
        assert session.title == "历史阶段会话：分子筛查（只读示例）"
        assert session.stage == "molecule"
        assert session.status == "active"
        assert list(
            MessageRow.objects.using("session")
            .filter(session=session)
            .order_by("seq")
            .values_list("role", "status")
        ) == [("user", "completed"), ("assistant", "completed")]

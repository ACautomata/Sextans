from __future__ import annotations

from io import StringIO

import pytest
from adapter.db.identity.models import User as UserRow
from adapter.db.session.models import Session as SessionRow
from django.core.management import call_command


class TestSeedDemoCommand:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_seed_demo_creates_accounts_without_any_legacy_session(self) -> None:
        call_command("seed_demo", stdout=StringIO())
        call_command("seed_demo", stdout=StringIO())

        assert set(
            UserRow.objects.using("default").values_list("username", flat=True)
        ) >= {"demo", "admin", "viewer"}
        assert SessionRow.objects.using("session").count() == 0

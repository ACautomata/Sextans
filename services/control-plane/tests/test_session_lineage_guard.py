from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.session.models import Session as SessionRow
from django.db import DatabaseError, transaction


class TestSessionLineageGuard:
    def make_row(
        self,
        *,
        tenant_id=None,
        session_id=None,
        parent_session_id=None,
        depth: int = 0,
        stage: str = "molecule",
    ) -> dict:
        now = datetime.now(UTC)
        return {
            "id": session_id or uuid4(),
            "tenant_id": tenant_id or uuid4(),
            "user_id": uuid4(),
            "stage": stage,
            "title": "lineage",
            "parent_session_id": parent_session_id,
            "handoff_id": None,
            "status": "active",
            "review_mode": "auto",
            "run_state": "idle",
            "active_run_id": None,
            "last_event_id": None,
            "depth": depth,
            "created_at": now,
            "updated_at": now,
            "last_message_at": None,
        }

    def insert(self, row: dict) -> SessionRow:
        return SessionRow.objects.using("session").create(**row)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_root_session_must_have_depth_zero(self) -> None:
        with pytest.raises(DatabaseError), transaction.atomic(using="session"):
            self.insert(self.make_row(depth=1))

    @pytest.mark.django_db(databases=["default", "session"])
    def test_child_depth_must_equal_parent_depth_plus_one(self) -> None:
        tenant_id = uuid4()
        root = self.insert(self.make_row(tenant_id=tenant_id, depth=0))
        with pytest.raises(DatabaseError), transaction.atomic(using="session"):
            self.insert(
                self.make_row(
                    tenant_id=tenant_id,
                    parent_session_id=root.id,
                    depth=2,
                    stage="formulation",
                )
            )
        child = self.insert(
            self.make_row(
                tenant_id=tenant_id,
                parent_session_id=root.id,
                depth=1,
                stage="formulation",
            )
        )
        assert child.depth == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_parent_must_exist_in_same_tenant(self) -> None:
        tenant_id = uuid4()
        other_tenant = uuid4()
        foreign_root = self.insert(self.make_row(tenant_id=other_tenant, depth=0))
        with pytest.raises(DatabaseError), transaction.atomic(using="session"):
            self.insert(
                self.make_row(
                    tenant_id=tenant_id,
                    parent_session_id=foreign_root.id,
                    depth=1,
                    stage="formulation",
                )
            )
        with pytest.raises(DatabaseError), transaction.atomic(using="session"):
            self.insert(
                self.make_row(
                    tenant_id=tenant_id,
                    parent_session_id=uuid4(),
                    depth=1,
                    stage="formulation",
                )
            )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_session_lineage_cycle_is_rejected(self) -> None:
        tenant_id = uuid4()
        root = self.insert(self.make_row(tenant_id=tenant_id, depth=0))
        child = self.insert(
            self.make_row(
                tenant_id=tenant_id,
                parent_session_id=root.id,
                depth=1,
                stage="formulation",
            )
        )
        grandchild = self.insert(
            self.make_row(
                tenant_id=tenant_id,
                parent_session_id=child.id,
                depth=2,
                stage="material",
            )
        )
        with pytest.raises(DatabaseError), transaction.atomic(using="session"):
            SessionRow.objects.using("session").filter(id=root.id).update(
                parent_session_id=grandchild.id, depth=3
            )
        with pytest.raises(DatabaseError), transaction.atomic(using="session"):
            SessionRow.objects.using("session").filter(id=child.id).update(
                parent_session_id=grandchild.id, depth=3
            )
        root.refresh_from_db(using="session")
        assert root.parent_session_id is None
        assert root.depth == 0

    @pytest.mark.django_db(databases=["default", "session"])
    def test_self_parent_is_rejected(self) -> None:
        session_id = uuid4()
        tenant_id = uuid4()
        with pytest.raises(DatabaseError), transaction.atomic(using="session"):
            self.insert(
                self.make_row(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    parent_session_id=session_id,
                    depth=1,
                )
            )

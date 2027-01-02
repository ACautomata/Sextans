from __future__ import annotations

from datetime import datetime
from uuid import UUID

from application.admin_identity.model import AdminAccount, AdminSetupState
from application.audit.model import AuditEntry
from application.compaction.model import CompactionSetting
from application.identity.model import InvalidIdentityInput, Tenant, User
from application.session.model import (
    TERMINAL_TOOL_CALL_STATUSES,
    InterruptNotPending,
    Message,
    ResumeRecord,
    Session,
    SessionBusy,
    ToolCall,
)
from django.contrib.auth.hashers import check_password, make_password
from django.db import IntegrityError, connections, transaction
from django.db.models import Q
from django.db.models.functions import Greatest, Lower
from sextans.contracts import InterruptResponse

from adapter.db.event_repository import DjangoEventRepository
from adapter.db.goal_safety import GoalSafety
from adapter.db.identity.models import AdminAccount as AdminAccountRow
from adapter.db.identity.models import AdminSetup as AdminSetupRow
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.identity.models import UserCompactionSetting as UserCompactionSettingRow
from adapter.db.identity.models import UserIdentity as UserIdentityRow
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.db.session.models import Goal, TaskEvent
from adapter.db.session.models import InterruptResume as InterruptResumeRow
from adapter.db.session.models import Message as MessageRow
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import ToolCall as ToolCallRow


class DjangoUserRepository:
    @staticmethod
    def _user_from_row(row: UserRow) -> User:
        return User(
            id=row.id,
            tenant_id=row.tenant_id,
            username=row.username,
            role=row.role,
            is_active=row.is_active,
            email=row.email,
            display_name=row.display_name,
            password_hash=row.password_hash,
            failed_login_count=row.failed_login_count,
            locked_until=row.locked_until,
            last_login_at=row.last_login_at,
        )

    @staticmethod
    def _tenant_from_row(row: TenantRow) -> Tenant:
        return Tenant(id=row.id, name=row.name, slug=row.slug, status=row.status)

    def find_by_username(self, username: str) -> User | None:
        row = (
            UserRow.objects.using("default")
            .annotate(username_lower=Lower("username"))
            .filter(username_lower=username.strip().lower())
            .first()
        )
        return self._user_from_row(row) if row else None

    def find_by_id(self, user_id: UUID) -> User | None:
        row = UserRow.objects.using("default").filter(id=user_id).first()
        return self._user_from_row(row) if row else None

    def find_by_email(self, email: str) -> User | None:
        row = (
            UserRow.objects.using("default")
            .filter(email__iexact=email, is_active=True)
            .order_by("created_at")
            .first()
        )
        return self._user_from_row(row) if row else None

    def find_by_external_identity(self, provider: str, subject: str) -> User | None:
        identity = (
            UserIdentityRow.objects.using("default")
            .filter(provider=provider, subject=subject)
            .select_related("user")
            .first()
        )
        return self._user_from_row(identity.user) if identity else None

    def link_external_identity(self, provider: str, subject: str, user_id: UUID) -> None:
        UserIdentityRow.objects.using("default").get_or_create(
            provider=provider, subject=subject, defaults={"user_id": user_id}
        )

    def find_tenant(self, tenant_id: UUID) -> Tenant | None:
        row = TenantRow.objects.using("default").filter(id=tenant_id).first()
        return self._tenant_from_row(row) if row else None

    def find_tenant_by_slug(self, slug: str) -> Tenant | None:
        row = TenantRow.objects.using("default").filter(slug=slug).first()
        return self._tenant_from_row(row) if row else None

    def record_login_failure(self, user_id: UUID, now: datetime) -> User:
        with transaction.atomic(using="default"):
            row = UserRow.objects.using("default").select_for_update().get(id=user_id)
            updated = self._user_from_row(row).record_login_failure(now)
            UserRow.objects.using("default").filter(id=user_id).update(
                failed_login_count=updated.failed_login_count,
                locked_until=updated.locked_until,
            )
        return updated

    def save_login_success(self, user: User, now: datetime) -> User | None:
        """Reset failures and record login under a row lock, unless locked meanwhile."""
        with transaction.atomic(using="default"):
            row = UserRow.objects.using("default").select_for_update().filter(id=user.id).first()
            if row is None:
                return None
            current = self._user_from_row(row)
            if current.is_locked(now):
                return None
            updated = current.record_login_success(now)
            UserRow.objects.using("default").filter(id=user.id).update(
                failed_login_count=updated.failed_login_count,
                locked_until=updated.locked_until,
                last_login_at=updated.last_login_at,
            )
        return updated


class DjangoAdminAccountRepository:
    @staticmethod
    def _admin_from_row(row: AdminAccountRow) -> AdminAccount:
        return AdminAccount(
            id=row.id,
            username=row.username,
            password_hash=row.password_hash,
            is_active=row.is_active,
            email=row.email,
            display_name=row.display_name,
            failed_login_count=row.failed_login_count,
            locked_until=row.locked_until,
            last_login_at=row.last_login_at,
        )

    def find_by_username(self, username: str) -> AdminAccount | None:
        row = (
            AdminAccountRow.objects.using("default")
            .annotate(username_lower=Lower("username"))
            .filter(username_lower=username.strip().lower())
            .first()
        )
        return self._admin_from_row(row) if row else None

    def find_by_id(self, admin_id: UUID) -> AdminAccount | None:
        row = AdminAccountRow.objects.using("default").filter(id=admin_id).first()
        return self._admin_from_row(row) if row else None

    def has_any(self) -> bool:
        return AdminAccountRow.objects.using("default").exists()

    def record_login_failure(self, admin_id: UUID, now: datetime) -> AdminAccount:
        with transaction.atomic(using="default"):
            row = AdminAccountRow.objects.using("default").select_for_update().get(id=admin_id)
            updated = self._admin_from_row(row).record_login_failure(now)
            AdminAccountRow.objects.using("default").filter(id=admin_id).update(
                failed_login_count=updated.failed_login_count,
                locked_until=updated.locked_until,
            )
        return updated

    def save_login_success(self, admin: AdminAccount, now: datetime) -> AdminAccount | None:
        with transaction.atomic(using="default"):
            row = (
                AdminAccountRow.objects.using("default")
                .select_for_update()
                .filter(id=admin.id)
                .first()
            )
            if row is None:
                return None
            current = self._admin_from_row(row)
            if current.is_locked(now):
                return None
            updated = current.record_login_success(now)
            AdminAccountRow.objects.using("default").filter(id=admin.id).update(
                failed_login_count=updated.failed_login_count,
                locked_until=updated.locked_until,
                last_login_at=updated.last_login_at,
            )
        return updated

    def find_tenant_by_slug(self, slug: str) -> Tenant | None:
        row = TenantRow.objects.using("default").filter(slug=slug).first()
        return DjangoUserRepository._tenant_from_row(row) if row else None

    def create_tenant_admin(self, tenant: Tenant, admin: AdminAccount) -> None:
        try:
            with transaction.atomic(using="default"):
                TenantRow.objects.using("default").create(
                    id=tenant.id,
                    name=tenant.name,
                    slug=tenant.slug,
                    status=tenant.status,
                )
                AdminAccountRow.objects.using("default").create(
                    id=admin.id,
                    username=admin.username,
                    email=admin.email,
                    password_hash=admin.password_hash,
                    display_name=admin.display_name,
                    is_active=admin.is_active,
                )
        except IntegrityError as error:
            raise InvalidIdentityInput("tenant slug or username already exists") from error


class DjangoAdminSetupRepository:
    @staticmethod
    def _state_from_row(row: AdminSetupRow) -> AdminSetupState:
        return AdminSetupState(
            setup_token=row.setup_token,
            failed_attempts=row.failed_attempts,
            locked_until=row.locked_until,
        )

    @staticmethod
    def _write(row: AdminSetupRow, state: AdminSetupState) -> AdminSetupRow:
        row.setup_token = state.setup_token
        row.failed_attempts = state.failed_attempts
        row.locked_until = state.locked_until
        row.save(update_fields=["setup_token", "failed_attempts", "locked_until", "updated_at"])
        return row

    def ensure_state(self) -> AdminSetupState:
        row, _ = AdminSetupRow.objects.using("default").get_or_create(pk=1)
        return self._state_from_row(row)

    def load_state(self) -> AdminSetupState | None:
        row = AdminSetupRow.objects.using("default").filter(pk=1).first()
        return self._state_from_row(row) if row else None

    def update_state(self, mutate) -> AdminSetupState:
        with transaction.atomic(using="default"):
            AdminSetupRow.objects.using("default").get_or_create(pk=1)
            row = AdminSetupRow.objects.using("default").select_for_update().get(pk=1)
            updated = mutate(self._state_from_row(row))
            self._write(row, updated)
        return updated

    def claim_setup_token(self, candidate: str) -> tuple[AdminSetupState, bool]:
        with transaction.atomic(using="default"):
            AdminSetupRow.objects.using("default").get_or_create(pk=1)
            row = AdminSetupRow.objects.using("default").select_for_update().get(pk=1)
            state = self._state_from_row(row)
            if state.setup_token:
                return state, False
            claimed = state.with_token(candidate)
            self._write(row, claimed)
            return claimed, True

    def complete_bootstrap(self, admin: AdminAccount) -> bool:
        with transaction.atomic(using="default"):
            AdminSetupRow.objects.using("default").get_or_create(pk=1)
            row = AdminSetupRow.objects.using("default").select_for_update().get(pk=1)
            if AdminAccountRow.objects.using("default").exists():
                return False
            AdminAccountRow.objects.using("default").create(
                id=admin.id,
                username=admin.username,
                email=admin.email,
                password_hash=admin.password_hash,
                display_name=admin.display_name,
                is_active=admin.is_active,
            )
            self._write(row, self._state_from_row(row).closed())
        return True


class DjangoCompactionSettingRepository:
    @staticmethod
    def _setting_from_row(row: UserCompactionSettingRow) -> CompactionSetting:
        return CompactionSetting(
            trigger_fraction=row.trigger_fraction,
            tail_fraction=row.tail_fraction,
            updated_at=row.updated_at,
        )

    def find_for_user(self, tenant_id: UUID, user_id: UUID) -> CompactionSetting | None:
        row = (
            UserCompactionSettingRow.objects.using("default")
            .filter(tenant_id=tenant_id, user_id=user_id)
            .first()
        )
        return self._setting_from_row(row) if row is not None else None

    def save_for_user(
        self, tenant_id: UUID, user_id: UUID, setting: CompactionSetting
    ) -> CompactionSetting:
        row, _ = UserCompactionSettingRow.objects.using("default").update_or_create(
            user_id=user_id,
            defaults={
                "tenant_id": tenant_id,
                "trigger_fraction": setting.trigger_fraction,
                "tail_fraction": setting.tail_fraction,
            },
        )
        return self._setting_from_row(row)


class DjangoPasswordHasher:
    def hash(self, raw_password: str) -> str:
        return make_password(raw_password)

    def verify(self, raw_password: str, encoded: str) -> bool:
        return check_password(raw_password, encoded)


class DjangoSessionRepository:
    @staticmethod
    def _session_from_row(row: SessionRow) -> Session:
        return Session(
            id=row.id,
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            kind=row.kind,
            title=row.title,
            status=row.status,
            depth=row.depth,
            created_at=row.created_at,
            updated_at=row.updated_at,
            last_message_at=row.last_message_at,
            parent_session_id=row.parent_session_id,
            review_mode=row.review_mode,
            run_state=row.run_state,
            active_run_id=row.active_run_id,
            last_run_id=row.last_run_id,
            waiting_for=list(row.waiting_for or []),
            last_event_id=row.last_event_id,
            run_claimed_at=row.run_claimed_at,
        )

    @staticmethod
    def _tool_call_from_row(row: ToolCallRow) -> ToolCall:
        return ToolCall(
            id=row.id,
            tenant_id=row.tenant_id,
            session_id=row.session_id,
            tool_call_id=row.tool_call_id,
            mcp_server=row.mcp_server,
            tool_name=row.tool_name,
            input=row.input or {},
            status=row.status,
            created_at=row.created_at,
            message_id=row.message_id,
            output=row.output,
            error=row.error,
            duration_ms=row.duration_ms,
            review_result=row.review_result,
            review_reason=row.review_reason,
        )

    @staticmethod
    def _message_from_row(row: MessageRow) -> Message:
        return Message(
            id=row.id,
            tenant_id=row.tenant_id,
            session_id=row.session_id,
            seq=row.seq,
            role=row.role,
            content=row.content,
            created_at=row.created_at,
            artifact_refs=[str(a) for a in (row.artifact_refs or [])],
            skill_activations=row.skill_activations or [],
            event_id=row.event_id,
            status=row.status,
        )

    def add(self, session: Session) -> None:
        SessionRow.objects.using("session").create(
            id=session.id,
            tenant_id=session.tenant_id,
            user_id=session.user_id,
            kind=session.kind,
            title=session.title,
            parent_session_id=session.parent_session_id,
            status=session.status,
            review_mode=session.review_mode,
            run_state=session.run_state,
            active_run_id=session.active_run_id,
            last_run_id=session.last_run_id,
            run_claimed_at=session.run_claimed_at,
            last_event_id=session.last_event_id,
            depth=session.depth,
            created_at=session.created_at,
            updated_at=session.updated_at,
            last_message_at=session.last_message_at,
        )

    def get(self, tenant_id: UUID, session_id: UUID) -> Session | None:
        row = SessionRow.objects.using("session").filter(tenant_id=tenant_id, id=session_id).first()
        if row is None:
            return None
        return self._session_from_row(row)

    def list_for_user(self, tenant_id: UUID, user_id: UUID, include_all: bool) -> list[Session]:
        qs = SessionRow.objects.using("session").filter(tenant_id=tenant_id)
        if not include_all:
            qs = qs.filter(user_id=user_id)
        rows = list(qs.order_by("-updated_at"))
        return [self._session_from_row(row) for row in rows]

    def lineage_for_user(self, tenant_id: UUID, user_id: UUID, include_all: bool) -> list[Session]:
        """Return the session lineage tree via a recursive CTE, ordered parents first."""
        owner_filter = "" if include_all else "AND user_id = %s"
        params: list[object] = [tenant_id]
        if not include_all:
            params.append(user_id)
        params.extend([tenant_id])
        if not include_all:
            params.append(user_id)
        sql = f"""
            WITH RECURSIVE tree AS (
                SELECT id, 0 AS level, ARRAY[id::text] AS path
                FROM session
                WHERE tenant_id = %s AND parent_session_id IS NULL {owner_filter}
                UNION ALL
                SELECT s.id, tree.level + 1, tree.path || s.id::text
                FROM session s
                JOIN tree ON s.parent_session_id = tree.id
                WHERE s.tenant_id = %s AND tree.level < 3 {owner_filter}
            )
            SELECT id FROM tree ORDER BY level, path
        """
        with connections["session"].cursor() as cursor:
            cursor.execute(sql, params)
            ordered_ids = [row[0] for row in cursor.fetchall()]
        if not ordered_ids:
            return []
        rows = {
            row.id: row
            for row in SessionRow.objects.using("session").filter(
                tenant_id=tenant_id, id__in=ordered_ids
            )
        }
        return [
            self._session_from_row(rows[session_id])
            for session_id in ordered_ids
            if session_id in rows
        ]

    def set_status(
        self, tenant_id: UUID, session_id: UUID, status: str, now: datetime
    ) -> Session | None:
        SessionRow.objects.using("session").filter(tenant_id=tenant_id, id=session_id).update(
            status=status, updated_at=now
        )
        return self.get(tenant_id, session_id)

    def archive(self, tenant_id: UUID, session_id: UUID, now: datetime) -> Session:
        with transaction.atomic(using="session"):
            row = (
                SessionRow.objects.using("session")
                .select_for_update()
                .get(tenant_id=tenant_id, id=session_id)
            )
            row.status = "archived"
            row.updated_at = now
            row.save(using="session", update_fields=["status", "updated_at"])
        return self._session_from_row(row)

    def _find_by_event_id(self, event_id: str) -> Message | None:
        row = MessageRow.objects.using("session").filter(event_id=event_id).first()
        return self._message_from_row(row) if row else None

    def claim_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        now: datetime,
        from_states: tuple[str, ...] = ("idle",),
        stale_before: datetime | None = None,
        run_id: str | None = None,
        *,
        expected_active_run_id: str | None = None,
    ) -> Session:
        with transaction.atomic(using="session"):
            sessions = SessionRow.objects.using("session").filter(
                tenant_id=tenant_id, id=session_id, kind="research_task"
            )
            claimable = Q(run_state__in=from_states, active_run_id=expected_active_run_id)
            if stale_before is not None:
                claimable |= Q(run_state="running") & (
                    Q(run_claimed_at__isnull=True) | Q(run_claimed_at__lt=stale_before)
                )
            updates: dict = {
                "run_state": "running",
                "active_run_id": run_id,
                "run_claimed_at": now,
                "updated_at": now,
            }
            if run_id is not None:
                updates["last_run_id"] = run_id
            updated = sessions.filter(claimable).update(**updates)
            row = sessions.first()
            if row is None:
                raise SessionBusy("missing")
            if not updated:
                raise SessionBusy(row.run_state)
        return self._session_from_row(row)

    def _update_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        *,
        expected_active_run_id: str | None,
        expected_states: tuple[str, ...],
        expected_claimed_at: datetime | None = None,
        expected_updated_at: datetime | None = None,
        activate: bool = False,
        failure: str | None = None,
        **updates: object,
    ) -> Session | None:
        """Compare the observed owner and state in the write, returning only that write."""
        sessions = SessionRow.objects.using("session").filter(
            tenant_id=tenant_id, id=session_id, kind="research_task"
        )
        owned = sessions.filter(active_run_id=expected_active_run_id, run_state__in=expected_states)
        # A fallback row timestamp also pins the observed lease to NULL.
        if expected_claimed_at is not None or expected_updated_at is not None:
            owned = owned.filter(run_claimed_at=expected_claimed_at)
        if expected_updated_at is not None:
            owned = owned.filter(updated_at=expected_updated_at)
        if activate:
            owned = owned.filter(status="initializing")
            updates["status"] = "active"
        # Keep the UPDATE row lock through the read so a later claim cannot
        # appear as the result of this write. A conflict never reads back.
        with transaction.atomic(using="session"):
            # A question can borrow the main lease while a goal waits for tools.
            # Its idle reply must return the lease without clearing that wait.
            if (
                updates.get("run_state") == "idle"
                and owned.select_for_update().exclude(waiting_for=[]).exists()
                and Goal.objects.filter(
                    session_id=session_id, status__in=["waiting", "paused"]
                ).exists()
            ):
                updates["run_state"] = "waiting"
                updates.pop("waiting_for", None)
            if not owned.update(**updates):
                return None
            if updates.get("run_state") == "interrupted":
                DjangoEventRepository.wait_goal(session_id)
            session = self._session_from_row(sessions.get())
            if updates.get("run_state") == "idle" and updates.get("last_run_id"):
                run_id = updates["last_run_id"]
                events = DjangoEventRepository()
                GoalSafety(session, run_id, events).finish(failure=failure)
                events.continue_goal(session, run_id)
            return session

    def set_active_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        run_id: str,
        now: datetime,
        *,
        expected_active_run_id: str | None = None,
    ) -> Session | None:
        return self._update_run(
            tenant_id,
            session_id,
            expected_active_run_id=expected_active_run_id,
            expected_states=("running",),
            active_run_id=run_id,
            run_claimed_at=Greatest("run_claimed_at", now),
            updated_at=Greatest("updated_at", now),
        )

    def release_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        now: datetime,
        *,
        run_id: str | None,
    ) -> Session | None:
        if run_id is None:
            return None
        return self._update_run(
            tenant_id,
            session_id,
            expected_active_run_id=run_id,
            expected_states=("running",),
            run_state="idle",
            active_run_id=None,
            run_claimed_at=None,
            updated_at=now,
        )

    def set_run_state(
        self,
        tenant_id: UUID,
        session_id: UUID,
        run_state: str,
        now: datetime,
        run_id: str | None = None,
        *,
        expected_active_run_id: str | None,
        expected_states: tuple[str, ...],
        expected_claimed_at: datetime | None = None,
        expected_updated_at: datetime | None = None,
        activate: bool = False,
        failure: str | None = None,
    ) -> Session | None:
        updates: dict = {
            "run_state": run_state,
            "run_claimed_at": Greatest("run_claimed_at", now) if run_state == "running" else None,
            "updated_at": Greatest("updated_at", now),
        }
        if run_id is not None:
            updates["last_run_id"] = run_id
        if run_state in {"idle", "cancelled", "archive_failed"}:
            updates["active_run_id"] = None
        if run_state in {"idle", "interrupted", "cancelled", "archive_failed"}:
            updates["waiting_for"] = []
        elif run_id is not None:
            updates["active_run_id"] = run_id
        return self._update_run(
            tenant_id,
            session_id,
            expected_active_run_id=expected_active_run_id,
            expected_states=expected_states,
            expected_claimed_at=expected_claimed_at,
            expected_updated_at=expected_updated_at,
            activate=activate,
            failure=failure,
            **updates,
        )

    def restore_interrupted(
        self,
        tenant_id: UUID,
        session_id: UUID,
        active_run_id: str | None,
        now: datetime,
        *,
        expected_run_id: str | None,
    ) -> Session | None:
        if expected_run_id is None:
            return None
        return self._update_run(
            tenant_id,
            session_id,
            expected_active_run_id=expected_run_id,
            expected_states=("running",),
            run_state="interrupted",
            active_run_id=active_run_id,
            run_claimed_at=None,
            updated_at=now,
        )

    def find_resume(
        self, tenant_id: UUID, session_id: UUID, idempotency_key: str
    ) -> ResumeRecord | None:
        row = (
            InterruptResumeRow.objects.using("session")
            .filter(
                tenant_id=tenant_id,
                session_id=session_id,
                idempotency_key=idempotency_key,
            )
            .first()
        )
        if row is None:
            return None
        fingerprint = row.fingerprint
        if fingerprint is None:
            # Older event-backed receipts still have an immutable decision. Without
            # proof of the original content a key cannot safely authorize a replay.
            response = (
                TaskEvent.objects.using("session")
                .filter(
                    task_id=session_id,
                    tenant_id=tenant_id,
                    event_id=f"interrupt:{idempotency_key}",
                    correlation_id=row.interrupt_id,
                    event_type__in=("interrupt.confirmed", "interrupt.rejected"),
                )
                .values_list("payload__response", flat=True)
                .first()
            )
            if response is not None:
                fingerprint = InterruptResponse.model_validate(response).fingerprint()
        return ResumeRecord(row.interrupt_id, row.run_id, fingerprint)

    def record_resume(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        interrupt_id: str,
        idempotency_key: str,
        fingerprint: str,
        run_id: str,
        now: datetime,
    ) -> None:
        try:
            with transaction.atomic(using="session"):
                InterruptResumeRow.objects.using("session").create(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    interrupt_id=interrupt_id,
                    idempotency_key=idempotency_key,
                    fingerprint=fingerprint,
                    run_id=run_id,
                    created_at=now,
                )
        except IntegrityError as exc:
            raise InterruptNotPending("idempotency key was already used") from exc

    def append_message(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        role: str,
        content: list[dict],
        now: datetime,
        event_id: str | None = None,
        status: str = "completed",
        stream_id: str | None = None,
        skill_activations: list[dict] | None = None,
    ) -> Message:
        if event_id is not None:
            existing = self._find_by_event_id(event_id)
            if existing is not None:
                return existing
        try:
            with transaction.atomic(using="session"):
                row = MessageRow.append(
                    tenant_id=tenant_id, session_id=session_id, role=role, content=content,
                    now=now, event_id=event_id, status=status, stream_id=stream_id,
                    skill_activations=skill_activations,
                )
        except IntegrityError:
            if event_id is None:
                raise
            existing = self._find_by_event_id(event_id)
            if existing is None:
                raise
            return existing
        return self._message_from_row(row)

    def list_messages(self, tenant_id: UUID, session_id: UUID) -> list[Message]:
        rows = (
            MessageRow.objects.using("session")
            .filter(tenant_id=tenant_id, session_id=session_id)
            .order_by("seq")
        )
        return [self._message_from_row(row) for row in rows]

    def delete_message(self, tenant_id: UUID, session_id: UUID, message_id: UUID) -> None:
        MessageRow.objects.using("session").filter(
            tenant_id=tenant_id, session_id=session_id, id=message_id
        ).delete()

    def set_review_mode(
        self, tenant_id: UUID, session_id: UUID, mode: str, now: datetime
    ) -> Session:
        with transaction.atomic(using="session"):
            row = (
                SessionRow.objects.using("session")
                .select_for_update()
                .get(tenant_id=tenant_id, id=session_id)
            )
            row.review_mode = mode
            row.updated_at = now
            row.save(using="session", update_fields=["review_mode", "updated_at"])
        return self._session_from_row(row)

    @staticmethod
    def _upsert_tool_call(
        *,
        tenant_id: UUID,
        session_id: UUID,
        tool_call_id: str,
        now: datetime,
        create_values: dict[str, object],
        update_values: dict[str, object],
    ) -> ToolCallRow:
        with transaction.atomic(using="session"):
            row, created = (
                ToolCallRow.objects.using("session")
                .select_for_update()
                .get_or_create(
                    session_id=session_id,
                    tool_call_id=tool_call_id,
                    defaults={"tenant_id": tenant_id, "created_at": now, **create_values},
                )
            )
            if not created and row.status not in TERMINAL_TOOL_CALL_STATUSES:
                for field, value in update_values.items():
                    setattr(row, field, value)
                row.save(using="session", update_fields=list(update_values))
        return row

    def record_tool_call_review(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        tool_call_id: str,
        tool_name: str,
        mcp_server: str,
        input: dict,
        decision: str,
        reason: str,
        now: datetime,
    ) -> ToolCall:
        denied = decision == "deny"
        status_value = "error" if denied else "pending"
        error = {"code": "REVIEW_DENIED", "message": reason} if denied else None
        row = self._upsert_tool_call(
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            now=now,
            create_values={
                "tool_name": tool_name,
                "mcp_server": mcp_server,
                "input": input,
                "review_result": decision,
                "review_reason": reason,
                "status": status_value,
                "error": error,
            },
            # A pending row may already describe execution with human-edited
            # arguments. Only the review reason is absent from tool_call.started.
            update_values={"review_reason": reason},
        )
        return self._tool_call_from_row(row)

    def record_tool_call_started(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        tool_call_id: str,
        tool_name: str,
        mcp_server: str,
        input: dict,
        review_result: str,
        now: datetime,
    ) -> ToolCall:
        row = self._upsert_tool_call(
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            now=now,
            create_values={
                "tool_name": tool_name,
                "mcp_server": mcp_server,
                "input": input,
                "review_result": review_result,
                "status": "pending",
            },
            update_values={
                "tenant_id": tenant_id,
                "tool_name": tool_name,
                "mcp_server": mcp_server,
                "input": input,
                "review_result": review_result,
                "status": "pending",
            },
        )
        return self._tool_call_from_row(row)

    def record_tool_call_completed(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        tool_call_id: str,
        tool_name: str,
        status: str,
        output: object,
        error: dict | None,
        duration_ms: int,
        review_result: str,
        now: datetime,
    ) -> ToolCall:
        mcp_server = output.get("mcp_server") if isinstance(output, dict) else None
        has_mcp_server = isinstance(mcp_server, str) and bool(mcp_server.strip())
        row, created = ToolCallRow.objects.using("session").update_or_create(
            session_id=session_id,
            tool_call_id=tool_call_id,
            defaults={
                "tenant_id": tenant_id,
                "tool_name": tool_name,
                "status": status,
                "output": output,
                "error": error,
                "duration_ms": duration_ms,
                "review_result": review_result,
            },
            create_defaults={
                "tenant_id": tenant_id,
                "tool_name": tool_name,
                "mcp_server": mcp_server if has_mcp_server else "unknown",
                "input": {},
                "status": status,
                "output": output,
                "error": error,
                "duration_ms": duration_ms,
                "review_result": review_result,
                "created_at": now,
            },
        )
        if not created and has_mcp_server:
            backfilled = (
                ToolCallRow.objects.using("session")
                .filter(pk=row.pk, mcp_server="unknown")
                .update(mcp_server=mcp_server)
            )
            if backfilled:
                row.mcp_server = mcp_server
        return self._tool_call_from_row(row)


class DjangoAuditRepository:
    @staticmethod
    def _entry_from_row(row: AuditLogRow) -> AuditEntry:
        return AuditEntry(
            id=row.id,
            tenant_id=row.tenant_id,
            actor_id=row.actor_id,
            action=row.action,
            outcome=row.outcome,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            request_id=row.request_id,
            ip=row.ip,
            user_agent=row.user_agent,
            detail=row.detail or {},
            created_at=row.created_at,
        )

    def append(self, entry: AuditEntry) -> None:
        row = AuditLogRow(
            id=entry.id,
            tenant_id=entry.tenant_id,
            actor_id=entry.actor_id,
            action=entry.action,
            outcome=entry.outcome,
            resource_type=entry.resource_type,
            resource_id=entry.resource_id,
            request_id=entry.request_id,
            ip=entry.ip,
            user_agent=entry.user_agent,
            detail=entry.detail,
            created_at=entry.created_at,
        )
        # PostgreSQL ON CONFLICT DO NOTHING preserves the first append on redelivery.
        AuditLogRow.objects.using("session").bulk_create([row], ignore_conflicts=True)

    def list_for_tenant(
        self,
        tenant_id: UUID,
        *,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        outcome: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        qs = AuditLogRow.objects.using("session").filter(tenant_id=tenant_id)
        return self._list(
            qs,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            created_from=created_from,
            created_to=created_to,
            limit=limit,
            offset=offset,
        )

    def list_all(
        self,
        *,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        outcome: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        qs = AuditLogRow.objects.using("session").all()
        return self._list(
            qs,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            created_from=created_from,
            created_to=created_to,
            limit=limit,
            offset=offset,
        )

    def _list(
        self,
        qs,
        *,
        action: str | None,
        resource_type: str | None,
        resource_id: UUID | None,
        outcome: str | None,
        created_from: datetime | None,
        created_to: datetime | None,
        limit: int,
        offset: int,
    ) -> list[AuditEntry]:
        if action is not None:
            qs = qs.filter(action=action)
        if resource_type is not None:
            qs = qs.filter(resource_type=resource_type)
        if resource_id is not None:
            qs = qs.filter(resource_id=resource_id)
        if outcome is not None:
            qs = qs.filter(outcome=outcome)
        if created_from is not None:
            qs = qs.filter(created_at__gte=created_from)
        if created_to is not None:
            qs = qs.filter(created_at__lte=created_to)
        rows = qs.order_by("-created_at", "-id")[offset : offset + limit]
        return [self._entry_from_row(row) for row in rows]

    def purge_before(self, cutoff: datetime) -> int:
        with connections["session"].cursor() as cursor:
            cursor.execute("SELECT purge_audit_logs_before(%s)", [cutoff])
            row = cursor.fetchone()
        return int(row[0]) if row else 0

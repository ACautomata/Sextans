from __future__ import annotations

from datetime import UTC, datetime

from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand
from sextans_common import DEMO_TENANT_ID, Uuid7

from adapter.db.identity.models import Tenant, User
from adapter.db.session.models import Message, Session


class Command(BaseCommand):
    help = "Create the demo tenant and local accounts (idempotent)"

    LEGACY_TITLE = "历史阶段会话：分子筛查（只读示例）"

    def handle(self, *args, **options):
        tenant, _ = Tenant.objects.using("default").get_or_create(
            slug="demo", defaults={"id": DEMO_TENANT_ID, "name": "演示租户"}
        )
        accounts = [
            ("demo", "demo1234", "member", "演示用户"),
            ("admin", "admin1234", "admin", "租户管理员"),
            ("viewer", "viewer1234", "viewer", "只读用户"),
        ]
        users = {}
        for username, password, role, display_name in accounts:
            user, created = User.objects.using("default").get_or_create(
                username=username,
                defaults={
                    "tenant": tenant,
                    "role": role,
                    "display_name": display_name,
                    "password_hash": make_password(password),
                },
            )
            if not created and not user.password_hash:
                user.password_hash = make_password(password)
                user.save(using="default", update_fields=["password_hash"])
            users[username] = user
            self.stdout.write(f"account {username} ready (role={role})")
        self._seed_legacy_session(tenant, users["demo"])

    def _seed_legacy_session(self, tenant: Tenant, user: User) -> None:
        sessions = Session.objects.using("session")
        if sessions.filter(
            tenant_id=tenant.id, user_id=user.id, kind="legacy_stage", title=self.LEGACY_TITLE
        ).exists():
            return
        now = datetime.now(UTC)
        session = sessions.create(
            id=Uuid7.new(),
            tenant_id=tenant.id,
            user_id=user.id,
            kind="legacy_stage",
            stage="molecule",
            title=self.LEGACY_TITLE,
            status="active",
            depth=0,
            created_at=now,
            updated_at=now,
            last_message_at=now,
        )
        messages = Message.objects.using("session")
        messages.create(
            id=Uuid7.new(),
            tenant_id=tenant.id,
            session=session,
            seq=1,
            role="user",
            content=[{"type": "text", "text": "筛查高镍三元电解液成膜添加剂候选分子。"}],
            artifact_refs=[],
            skill_activations=[],
            status="completed",
            created_at=now,
        )
        messages.create(
            id=Uuid7.new(),
            tenant_id=tenant.id,
            session=session,
            seq=2,
            role="assistant",
            content=[{"type": "text", "text": "历史阶段会话仅保留只读消息与证据，不能继续写入。"}],
            artifact_refs=[],
            skill_activations=[],
            status="completed",
            created_at=now,
        )
        self.stdout.write(f"legacy stage session {self.LEGACY_TITLE} ready (read-only)")

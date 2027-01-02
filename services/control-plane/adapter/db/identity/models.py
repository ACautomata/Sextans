from __future__ import annotations

from django.db import models
from django.db.models.functions import Lower
from sextans.common import Uuid7


class Tenant(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    name = models.TextField()
    slug = models.TextField(unique=True)
    status = models.TextField(default="active")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "identity_db"
        db_table = "tenant"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["active", "suspended"]),
                name="tenant_status_valid",
            )
        ]


class User(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, db_column="tenant_id")
    username = models.TextField()
    email = models.TextField(null=True, blank=True)
    password_hash = models.TextField(null=True)
    display_name = models.TextField(null=True)
    role = models.TextField(default="member")
    is_active = models.BooleanField(default=True)
    last_login_at = models.DateTimeField(null=True)
    failed_login_count = models.IntegerField(default=0)
    locked_until = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "identity_db"
        db_table = "user"
        indexes = [
            models.Index(fields=["tenant", "role"], name="user_tenant_role_idx"),
            models.Index(fields=["locked_until"], name="user_locked_until_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(role__in=["member", "viewer"]),
                name="user_role_valid",
            ),
            models.UniqueConstraint(Lower("username"), name="user_username_lower_unique"),
        ]


class UserIdentity(models.Model):
    """External identity (OIDC) linked to a domain user."""

    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, db_column="user_id", related_name="identities"
    )
    provider = models.TextField()
    subject = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "identity_db"
        db_table = "user_identity"
        indexes = [models.Index(fields=["user"], name="user_identity_user_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "subject"], name="user_identity_provider_subject_unique"
            )
        ]


class AdminAccount(models.Model):
    """Management-portal administrator account, separate from workbench users."""

    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    username = models.TextField()
    email = models.TextField(null=True, blank=True)
    password_hash = models.TextField()
    display_name = models.TextField(null=True)
    is_active = models.BooleanField(default=True)
    last_login_at = models.DateTimeField(null=True)
    failed_login_count = models.IntegerField(default=0)
    locked_until = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "identity_db"
        db_table = "admin_account"
        indexes = [models.Index(fields=["locked_until"], name="admin_account_locked_until_idx")]
        constraints = [
            models.UniqueConstraint(
                Lower("username"), name="admin_account_username_lower_unique"
            )
        ]


class AdminSetup(models.Model):
    """Singleton bootstrap state: setup token and failed-verification lockout."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    setup_token = models.TextField(null=True)
    failed_attempts = models.IntegerField(default=0)
    locked_until = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "identity_db"
        db_table = "admin_setup"


class UserCompactionSetting(models.Model):
    """One context-compaction setting per user, shared by all their research tasks."""

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, primary_key=True, db_column="user_id"
    )
    tenant_id = models.UUIDField()
    trigger_fraction = models.FloatField()
    tail_fraction = models.FloatField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "identity_db"
        db_table = "user_compaction_setting"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(trigger_fraction__gt=0, trigger_fraction__lte=1)
                & models.Q(tail_fraction__gt=0)
                & models.Q(tail_fraction__lt=models.F("trigger_fraction")),
                name="user_compaction_setting_range_valid",
            )
        ]

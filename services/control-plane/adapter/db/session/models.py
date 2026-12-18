from __future__ import annotations

from django.contrib.postgres.fields import ArrayField
from django.db import models
from sextans_common import Uuid7


class Session(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    user_id = models.UUIDField()
    stage = models.TextField()
    title = models.TextField(null=True, blank=True)
    parent_session_id = models.UUIDField(null=True, blank=True)
    handoff_id = models.UUIDField(null=True, blank=True)
    status = models.TextField(default="active")
    depth = models.SmallIntegerField(default=0)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    last_message_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "session_db"
        db_table = "session"
        indexes = [
            models.Index(
                fields=["tenant_id", "user_id", "-updated_at"], name="session_tenant_user_idx"
            ),
            models.Index(
                fields=["tenant_id", "parent_session_id"], name="session_tenant_parent_idx"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(stage__in=["molecule", "formulation", "material"]),
                name="session_stage_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["initializing", "initializing_failed", "active", "archived"]
                ),
                name="session_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(depth__gte=0, depth__lte=3), name="session_depth_valid"
            ),
            models.CheckConstraint(
                condition=~models.Q(id=models.F("parent_session_id")), name="session_no_self_parent"
            ),
        ]


class Message(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    session = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="session_id")
    seq = models.BigIntegerField()
    role = models.TextField()
    content = models.JSONField()
    artifact_refs = ArrayField(models.UUIDField(), default=list)
    skill_activations = models.JSONField(default=list)
    event_id = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        app_label = "session_db"
        db_table = "message"
        constraints = [
            models.UniqueConstraint(fields=["session", "seq"], name="message_session_seq_unique"),
            models.UniqueConstraint(
                fields=["event_id"],
                condition=models.Q(event_id__isnull=False),
                name="message_event_id_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=["user", "assistant", "tool", "system"]),
                name="message_role_valid",
            ),
            models.CheckConstraint(condition=models.Q(seq__gte=1), name="message_seq_positive"),
        ]
        indexes = [
            models.Index(
                fields=["tenant_id", "session", "seq"], name="message_tenant_session_seq_idx"
            )
        ]

from __future__ import annotations

from django.contrib.postgres.fields import ArrayField
from django.db import models
from sextans_common import Uuid7


class RawArchiveRecord(models.Model):
    """Permanent archive fact; no session foreign key means no deletion cascade."""

    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    user_id = models.UUIDField()
    session_id = models.UUIDField()
    run_id = models.TextField()
    sequence = models.BigIntegerField()
    actor_kind = models.TextField(default="main_assistant")
    role = models.TextField(default="member")
    kind = models.TextField()
    payload_json = models.JSONField(null=True, blank=True)
    payload_text = models.TextField(null=True, blank=True)
    object_key = models.TextField(null=True, blank=True)
    staging_key = models.TextField(null=True, blank=True)
    sha256 = models.CharField(max_length=64)
    byte_length = models.BigIntegerField()
    source = models.TextField(default="raw_runtime")
    complete = models.BooleanField(default=False)
    integrity = models.TextField(default="pending")
    staged_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()
    correlation_id = models.TextField(null=True, blank=True)
    causation_id = models.TextField(null=True, blank=True)
    record_refs = ArrayField(models.UUIDField(), default=list)

    class Meta:
        app_label = "session_db"
        db_table = "raw_archive_record"
        indexes = [
            models.Index(
                fields=["tenant_id", "session_id", "sequence"], name="raw_archive_scope_seq_idx"
            ),
            models.Index(fields=["tenant_id", "object_key"], name="raw_archive_object_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["session_id", "sequence"], name="raw_archive_session_seq_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(sequence__gte=1), name="raw_archive_seq_positive"
            ),
            models.CheckConstraint(
                condition=models.Q(sha256__regex=r"^[0-9a-f]{64}$"),
                name="raw_archive_sha256_format",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source__in=["raw_runtime", "historical_checkpoint", "historical_message"]
                ),
                name="raw_archive_source_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(integrity__in=["pending", "complete", "limited"]),
                name="raw_archive_integrity_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(complete=False) | models.Q(completed_at__isnull=False),
                name="raw_archive_completion_marker",
            ),
        ]

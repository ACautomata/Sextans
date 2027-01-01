from __future__ import annotations

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.utils import timezone
from sextans.common import Uuid7
from sextans.contracts import SCHEMA_VERSION


class Session(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    user_id = models.UUIDField()
    stage = models.TextField(null=True, blank=True)
    kind = models.TextField(default="legacy_stage")
    title = models.TextField(null=True, blank=True)
    parent_session_id = models.UUIDField(null=True, blank=True)
    handoff_id = models.UUIDField(null=True, blank=True)
    status = models.TextField(default="active")
    review_mode = models.TextField(default="auto")
    run_state = models.TextField(default="idle")
    active_run_id = models.TextField(null=True, blank=True)
    last_run_id = models.TextField(null=True, blank=True)
    run_claimed_at = models.DateTimeField(null=True, blank=True)
    waiting_for = models.JSONField(default=list)
    last_event_id = models.TextField(null=True, blank=True)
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
                condition=(
                    models.Q(kind="research_task", stage__isnull=True)
                    | models.Q(
                        kind="legacy_stage",
                        stage__in=["molecule", "formulation", "material"],
                    )
                ),
                name="session_kind_stage_valid",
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
                condition=models.Q(review_mode__in=["auto", "manual"]),
                name="session_review_mode_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    run_state__in=[
                        "idle",
                        "running",
                        "interrupted",
                        "waiting",
                        "cancelled",
                        "archive_failed",
                    ]
                ),
                name="session_run_state_valid",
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
    status = models.TextField(default="completed")
    created_at = models.DateTimeField()

    @classmethod
    def append(
        cls, *, tenant_id, session_id, role, content, now, event_id,
        status="completed", stream_id=None, skill_activations=None,
    ):
        """Serialize sequence allocation under the caller's session transaction."""
        session_row = (
            Session.objects.using("session")
            .select_for_update()
            .get(tenant_id=tenant_id, id=session_id)
        )
        current_max = (
            cls.objects.using("session")
            .filter(session_id=session_id)
            .aggregate(max_seq=models.Max("seq"))["max_seq"]
            or 0
        )
        row = cls.objects.using("session").create(
            tenant_id=tenant_id,
            session=session_row,
            seq=current_max + 1,
            role=role,
            content=content,
            created_at=now,
            event_id=event_id,
            status=status,
            skill_activations=skill_activations or [],
        )
        session_row.last_message_at = now
        session_row.updated_at = now
        update_fields = ["last_message_at", "updated_at"]
        if stream_id is not None:
            session_row.last_event_id = stream_id
            update_fields.append("last_event_id")
        session_row.save(using="session", update_fields=update_fields)
        return row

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
            models.CheckConstraint(
                condition=models.Q(status__in=["completed", "cancelled"]),
                name="message_status_valid",
            ),
            models.CheckConstraint(condition=models.Q(seq__gte=1), name="message_seq_positive"),
        ]
        indexes = [
            models.Index(
                fields=["tenant_id", "session", "seq"], name="message_tenant_session_seq_idx"
            )
        ]


class AuditLog(models.Model):
    """Append-only audit trail (180-day retention, enforced by a DB trigger)."""

    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    actor_id = models.UUIDField(null=True, blank=True)
    action = models.TextField()
    resource_type = models.TextField(null=True, blank=True)
    resource_id = models.UUIDField(null=True, blank=True)
    outcome = models.TextField()
    request_id = models.TextField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(null=True, blank=True)
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField()

    class Meta:
        app_label = "session_db"
        db_table = "audit_log"
        indexes = [
            models.Index(fields=["tenant_id", "-created_at"], name="audit_tenant_created_idx"),
            models.Index(
                fields=["tenant_id", "resource_type", "resource_id"],
                name="audit_tenant_resource_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(outcome__in=["success", "denied", "error"]),
                name="audit_outcome_valid",
            )
        ]


class ToolCall(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    session = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="session_id")
    message_id = models.UUIDField(null=True, blank=True)
    tool_call_id = models.TextField()
    mcp_server = models.TextField()
    tool_name = models.TextField()
    input = models.JSONField(default=dict)
    output = models.JSONField(null=True, blank=True)
    status = models.TextField(default="pending")
    error = models.JSONField(null=True, blank=True)
    duration_ms = models.IntegerField(null=True, blank=True)
    review_result = models.TextField(null=True, blank=True)
    review_reason = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        app_label = "session_db"
        db_table = "tool_call"
        constraints = [
            models.UniqueConstraint(
                fields=["session", "tool_call_id"], name="tool_call_session_call_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "success", "error", "timeout"]),
                name="tool_call_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(review_result__isnull=True)
                | models.Q(review_result__in=["allow", "escalate", "deny"]),
                name="tool_call_review_result_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["tenant_id", "session", "created_at"],
                name="tool_call_tenant_session_idx",
            )
        ]


class Artifact(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    session = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="session_id")
    artifact_type = models.TextField()
    title = models.TextField()
    summary = models.TextField(default="")
    payload = models.JSONField(default=dict)
    object_key = models.TextField(null=True, blank=True)
    status = models.TextField(default="pending_review")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField(null=True, blank=True)
    refs = models.JSONField(default=list)
    revision = models.PositiveIntegerField(default=1)
    supersedes_artifact_id = models.UUIDField(null=True, blank=True)
    validation_state = models.TextField(default="unverified")
    validation_report = models.JSONField(null=True, blank=True)

    class Meta:
        app_label = "session_db"
        db_table = "artifact"
        indexes = [
            models.Index(
                fields=["tenant_id", "session", "created_at"],
                name="artifact_tenant_session_idx",
            )
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    artifact_type__in=[
                        "molecule_candidates",
                        "formulation_candidates",
                        "evidence_list",
                        "experiment_plan",
                        "experiment_planning_report",
                    ]
                ),
                name="artifact_type_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["pending_review", "approved", "rejected"]),
                name="artifact_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    validation_state__in=["verified", "failed", "indeterminate", "unverified"]
                ),
                name="artifact_validation_state_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(revision__gte=1), name="artifact_revision_positive"
            ),
        ]


class HandoffDocument(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    schema_version = models.TextField(default=SCHEMA_VERSION)
    tenant_id = models.UUIDField()
    from_session_id = models.UUIDField()
    to_session_id = models.UUIDField(null=True, blank=True)
    from_stage = models.TextField()
    to_stage = models.TextField()
    instruction = models.TextField(default="")
    prompt = models.TextField()
    payload = models.JSONField(default=dict)
    artifact_refs = ArrayField(models.UUIDField(), default=list)
    suggested_skills = ArrayField(models.TextField(), default=list)
    redaction_notes = ArrayField(models.TextField(), default=list)
    context_report = models.JSONField(default=dict)
    status = models.TextField(default="draft")
    created_by = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    idempotency_key = models.TextField(null=True, blank=True)

    class Meta:
        app_label = "session_db"
        db_table = "handoff_document"
        indexes = [
            models.Index(fields=["tenant_id", "from_session_id"], name="handoff_tenant_from_idx"),
            models.Index(fields=["tenant_id", "to_session_id"], name="handoff_tenant_to_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "from_session_id", "idempotency_key"],
                condition=models.Q(idempotency_key__isnull=False),
                name="handoff_tenant_session_idempotency_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["draft", "confirmed", "failed"]),
                name="handoff_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(from_stage__in=["molecule", "formulation", "material"]),
                name="handoff_from_stage_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(to_stage__in=["molecule", "formulation", "material"]),
                name="handoff_to_stage_valid",
            ),
        ]


class InterruptResume(models.Model):
    """Completed interrupt resume receipt keyed by session + Idempotency-Key."""

    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    session = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="session_id")
    interrupt_id = models.TextField()
    idempotency_key = models.TextField()
    fingerprint = models.CharField(max_length=64, null=True)
    run_id = models.TextField()
    created_at = models.DateTimeField()

    class Meta:
        app_label = "session_db"
        db_table = "interrupt_resume"
        constraints = [
            models.UniqueConstraint(
                fields=["session", "idempotency_key"],
                name="interrupt_resume_session_key_unique",
            )
        ]


class OutboxEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    aggregate_type = models.TextField()
    aggregate_id = models.UUIDField()
    event_type = models.TextField()
    payload = models.JSONField(default=dict)
    status = models.TextField(default="pending")
    attempts = models.IntegerField(default=0)
    created_at = models.DateTimeField()
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "session_db"
        db_table = "outbox_event"
        indexes = [
            models.Index(
                fields=["status", "created_at"],
                name="outbox_pending_idx",
                condition=models.Q(status="pending"),
            )
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "published", "failed"]),
                name="outbox_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(attempts__gte=0), name="outbox_attempts_valid"
            ),
        ]


class TaskEvent(models.Model):
    event_id = models.TextField(primary_key=True)
    tenant_id = models.UUIDField()
    task = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="task_id")
    actor_kind = models.TextField()
    actor_id = models.TextField()
    sequence = models.BigIntegerField()
    causal_id = models.TextField(null=True, blank=True)
    correlation_id = models.TextField()
    occurred_at = models.DateTimeField()
    schema_version = models.TextField(default=SCHEMA_VERSION)
    event_type = models.TextField()
    payload = models.JSONField(default=dict)
    received_at = models.DateTimeField()
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "session_db"
        db_table = "task_event"
        constraints = [
            models.UniqueConstraint(fields=["task", "sequence"], name="task_event_sequence_unique"),
            models.CheckConstraint(
                condition=models.Q(sequence__gte=1), name="task_event_sequence_positive"
            ),
        ]


class InboxReceipt(models.Model):
    event = models.OneToOneField(
        TaskEvent, on_delete=models.CASCADE, primary_key=True, db_column="event_id"
    )
    tenant_id = models.UUIDField()
    task = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="task_id")
    status = models.TextField(default="received")
    received_at = models.DateTimeField()
    processed_at = models.DateTimeField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_token = models.TextField(null=True, blank=True)
    attempts = models.IntegerField(default=0)

    class Meta:
        app_label = "session_db"
        db_table = "event_inbox"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["received", "processing", "processed"]),
                name="inbox_status_valid",
            )
        ]


class TaskEventOutbox(models.Model):
    id = models.UUIDField(primary_key=True)
    tenant_id = models.UUIDField()
    task = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="task_id")
    event_type = models.TextField()
    payload = models.JSONField(default=dict)
    idempotency_key = models.TextField(unique=True)
    created_at = models.DateTimeField()
    published_at = models.DateTimeField(null=True, blank=True)
    attempts = models.IntegerField(default=0)

    class Meta:
        app_label = "session_db"
        db_table = "task_event_outbox"
        indexes = [
            models.Index(fields=["published_at", "created_at"], name="task_outbox_pending_idx")
        ]


class Teammate(models.Model):
    goal_id = models.UUIDField(null=True)
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    user_id = models.UUIDField()
    task = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="task_id")
    actor_id = models.TextField(unique=True)
    role = models.TextField()
    name = models.TextField()
    assignment = models.TextField()
    tools = models.JSONField(default=list)
    context_refs = models.JSONField(default=list)
    budget = models.JSONField(default=dict)
    idempotency_key = models.TextField()
    tool_call_id = models.TextField(default="")
    status = models.TextField(default="created")
    run_id = models.TextField(null=True, blank=True)
    result = models.TextField(null=True, blank=True)
    error = models.JSONField(null=True, blank=True)
    raw_record_refs = models.JSONField(default=list)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    deadline_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "session_db"
        db_table = "teammate"
        indexes = [
            models.Index(fields=["tenant_id", "task", "status"], name="teammate_scope_status_idx")
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["task", "idempotency_key"], name="teammate_task_idempotency_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "created",
                        "executing",
                        "waiting",
                        "completed",
                        "failed",
                        "cancelled",
                    ]
                ),
                name="teammate_status_valid",
            ),
        ]


class RawArchiveRecord(models.Model):
    """Permanent archive fact; no session foreign key means no deletion cascade."""

    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    user_id = models.UUIDField()
    session_id = models.UUIDField()
    run_id = models.TextField()
    sequence = models.BigIntegerField()
    actor_kind = models.TextField(default="main_assistant")
    actor_id = models.TextField(default="main")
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


class TeamTask(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    user_id = models.UUIDField()
    research_task = models.ForeignKey(
        Session, on_delete=models.CASCADE, db_column="research_task_id"
    )
    parent_task_id = models.UUIDField(null=True, blank=True)
    title = models.TextField()
    detail = models.TextField(default="")
    requires_numerical = models.BooleanField(default=False)
    creator_actor_id = models.TextField()
    assignee_actor_id = models.TextField()
    status = models.TextField(default="pending")
    dependencies = models.JSONField(default=list)
    result = models.TextField(null=True, blank=True)
    blocked_reason = models.TextField(null=True, blank=True)
    error = models.JSONField(null=True, blank=True)
    record_refs = models.JSONField(default=list)
    version = models.PositiveIntegerField(default=1)
    idempotency_key = models.TextField()
    tool_call_id = models.TextField(default="")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        app_label = "session_db"
        db_table = "team_task"
        constraints = [
            models.UniqueConstraint(
                fields=["research_task", "idempotency_key"], name="team_task_idempotency_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "pending",
                        "ready",
                        "executing",
                        "blocked",
                        "completed",
                        "failed",
                        "cancelled",
                    ]
                ),
                name="team_task_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=1), name="team_task_version_positive"
            ),
            models.CheckConstraint(
                condition=~models.Q(id=models.F("parent_task_id")), name="team_task_no_self_parent"
            ),
        ]


class TeamMessage(models.Model):
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    user_id = models.UUIDField()
    research_task = models.ForeignKey(
        Session, on_delete=models.CASCADE, db_column="research_task_id"
    )
    task_id = models.UUIDField()
    sender_actor_id = models.TextField()
    recipient_actor_id = models.TextField()
    content = models.TextField()
    causal_id = models.TextField(null=True, blank=True)
    correlation_id = models.TextField()
    record_refs = models.JSONField(default=list)
    idempotency_key = models.TextField()
    created_at = models.DateTimeField()

    class Meta:
        app_label = "session_db"
        db_table = "team_message"
        constraints = [
            models.UniqueConstraint(
                fields=["research_task", "sender_actor_id", "idempotency_key"],
                name="team_message_idempotency_unique",
            )
        ]


class ReviewConfirmation(models.Model):
    """Authoritative, versioned human gate bound to one actor/run/tool-call batch."""

    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    tenant_id = models.UUIDField()
    session = models.ForeignKey(Session, on_delete=models.CASCADE, db_column="session_id")
    interrupt_id = models.TextField(unique=True)
    actor_kind = models.TextField(default="main_assistant")
    actor_id = models.TextField(default="main")
    run_id = models.TextField()
    user_id = models.UUIDField()
    reviews = models.JSONField(default=list)
    version = models.PositiveIntegerField(default=1)
    status = models.TextField(default="pending")
    decided_by = models.UUIDField(null=True, blank=True)
    decision = models.JSONField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    resume_run_id = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        app_label = "session_db"
        db_table = "review_confirmation"
        indexes = [
            models.Index(
                fields=["session", "actor_id", "status"], name="review_gate_actor_status_idx"
            )
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "decided", "resolved", "cancelled"]),
                name="review_confirmation_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=1), name="review_confirmation_version_positive"
            ),
        ]


GOAL_TERMINAL = ("completed", "cancelled")


class Goal(models.Model):
    budget = models.PositiveBigIntegerField(null=True)
    used = models.PositiveBigIntegerField(default=0)
    safety = models.JSONField(default=dict)

    @property
    def usage_unresolved(self):
        return bool(self.budget and self.status not in GOAL_TERMINAL and GoalCall.unresolved(self))

    @property
    def notice(self):
        return self.safety.get("notice", "")

    previous_objectives = models.JSONField(default=list)
    generation = models.PositiveIntegerField(default=0)
    id = models.UUIDField(primary_key=True, default=Uuid7.new, editable=False)
    session = models.ForeignKey(Session, on_delete=models.CASCADE)
    tenant_id = models.UUIDField()
    request_id = models.UUIDField()
    progress = models.JSONField(default=list)
    report = models.JSONField(default=dict)
    objective = models.TextField()
    status = models.TextField(default="running")
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "session_db"
        db_table = "goal"
        constraints = [
            models.UniqueConstraint(
                fields=["session"], condition=~models.Q(status__in=GOAL_TERMINAL),
                name="goal_one_unfinished",
            ),
            models.UniqueConstraint(fields=["session", "request_id"], name="goal_request_unique"),
        ]

    @classmethod
    def current_data(cls, tenant_id, session_id):
        goal = cls.objects.filter(tenant_id=tenant_id, session_id=session_id).exclude(
            status__in=GOAL_TERMINAL
        ).first()
        if goal is None:
            return None
        return {
            "generation": goal.generation, "notice": goal.notice,
            "report": goal.report, "progress": goal.progress[-1:],
            "id": str(goal.id), "objective": goal.objective,
            "original": goal.previous_objectives[0] if goal.previous_objectives else goal.objective,
            "revision": goal.revision, "status": goal.status,
            "budget": goal.budget, "used": goal.used,
        }


class GoalCall(models.Model):
    UNMETERED = (
        "调用用量尚未核实，追加额度无法恢复。若服务商始终未返回用量，"
        "请取消目标后重新设置。已有成果会保留。"
    )
    admitted_at = models.DateTimeField(default=timezone.now)
    missing_usage = models.BooleanField(default=False)

    @classmethod
    def unresolved(cls, goal):
        return cls.objects.filter(goal=goal, tokens=None, missing_usage=True).exists()

    call_id = models.UUIDField()
    goal = models.ForeignKey(Goal, on_delete=models.CASCADE)
    run_id = models.TextField()
    actor_id = models.TextField()
    tokens = models.PositiveBigIntegerField(null=True)

    class Meta:
        app_label = "session_db"
        db_table = "goal_call"
        constraints = [
            models.UniqueConstraint(fields=["goal", "call_id"], name="goal_call_unique")
        ]

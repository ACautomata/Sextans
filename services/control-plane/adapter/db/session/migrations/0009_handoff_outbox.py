# Generated manually for ticket #29 (handoff documents and transactional outbox).

import django.contrib.postgres.fields
import sextans_common
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("session_db", "0007_artifact"),
    ]

    operations = [
        migrations.CreateModel(
            name="HandoffDocument",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=sextans_common.Uuid7.new,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("tenant_id", models.UUIDField()),
                ("from_session_id", models.UUIDField()),
                ("to_session_id", models.UUIDField(blank=True, null=True)),
                ("from_stage", models.TextField()),
                ("to_stage", models.TextField()),
                ("instruction", models.TextField(default="")),
                ("prompt", models.TextField()),
                ("payload", models.JSONField(default=dict)),
                (
                    "artifact_refs",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.UUIDField(), default=list, size=None
                    ),
                ),
                (
                    "suggested_skills",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.TextField(), default=list, size=None
                    ),
                ),
                (
                    "redaction_notes",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.TextField(), default=list, size=None
                    ),
                ),
                ("status", models.TextField(default="draft")),
                ("created_by", models.UUIDField(blank=True, null=True)),
                ("created_at", models.DateTimeField()),
                ("confirmed_at", models.DateTimeField(blank=True, null=True)),
                ("idempotency_key", models.TextField(blank=True, null=True)),
            ],
            options={
                "db_table": "handoff_document",
                "indexes": [
                    models.Index(
                        fields=["tenant_id", "from_session_id"],
                        name="handoff_tenant_from_idx",
                    ),
                    models.Index(
                        fields=["tenant_id", "to_session_id"],
                        name="handoff_tenant_to_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("idempotency_key__isnull", False)),
                        fields=("tenant_id", "idempotency_key"),
                        name="handoff_tenant_idempotency_unique",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("status__in", ["draft", "confirmed", "failed"])),
                        name="handoff_status_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("from_stage__in", ["molecule", "formulation", "material"])
                        ),
                        name="handoff_from_stage_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("to_stage__in", ["molecule", "formulation", "material"])
                        ),
                        name="handoff_to_stage_valid",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="OutboxEvent",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=sextans_common.Uuid7.new,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("tenant_id", models.UUIDField()),
                ("aggregate_type", models.TextField()),
                ("aggregate_id", models.UUIDField()),
                ("event_type", models.TextField()),
                ("payload", models.JSONField(default=dict)),
                ("status", models.TextField(default="pending")),
                ("attempts", models.IntegerField(default=0)),
                ("created_at", models.DateTimeField()),
                ("published_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "outbox_event",
                "indexes": [
                    models.Index(
                        condition=models.Q(("status", "pending")),
                        fields=["status", "created_at"],
                        name="outbox_pending_idx",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("status__in", ["pending", "published", "failed"])
                        ),
                        name="outbox_status_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("attempts__gte", 0)),
                        name="outbox_attempts_valid",
                    ),
                ],
            },
        ),
    ]

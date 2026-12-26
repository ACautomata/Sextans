import sextans.common
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0021_archive_failed_run_state")]

    operations = [
        migrations.CreateModel(
            name="Teammate",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=sextans.common.Uuid7.new,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("tenant_id", models.UUIDField()),
                ("user_id", models.UUIDField()),
                ("actor_id", models.TextField(unique=True)),
                ("role", models.TextField()),
                ("name", models.TextField()),
                ("assignment", models.TextField()),
                ("tools", models.JSONField(default=list)),
                ("context_refs", models.JSONField(default=list)),
                ("budget", models.JSONField(default=dict)),
                ("idempotency_key", models.TextField()),
                ("tool_call_id", models.TextField(default="")),
                ("status", models.TextField(default="created")),
                ("run_id", models.TextField(blank=True, null=True)),
                ("result", models.TextField(blank=True, null=True)),
                ("error", models.JSONField(blank=True, null=True)),
                ("raw_record_refs", models.JSONField(default=list)),
                ("created_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField()),
                ("deadline_at", models.DateTimeField(blank=True, null=True)),
                (
                    "task",
                    models.ForeignKey(
                        db_column="task_id",
                        on_delete=models.deletion.CASCADE,
                        to="session_db.session",
                    ),
                ),
            ],
            options={"db_table": "teammate"},
        ),
        migrations.AddConstraint(
            model_name="teammate",
            constraint=models.UniqueConstraint(
                fields=("task", "idempotency_key"), name="teammate_task_idempotency_unique"
            ),
        ),
        migrations.AddConstraint(
            model_name="teammate",
            constraint=models.CheckConstraint(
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
        ),
        migrations.AddIndex(
            model_name="teammate",
            index=models.Index(
                fields=["tenant_id", "task", "status"], name="teammate_scope_status_idx"
            ),
        ),
    ]

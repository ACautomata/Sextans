from django.db import migrations, models
import django.db.models.deletion
import sextans.common


class Migration(migrations.Migration):
    dependencies = [("session_db", "0024_team_board")]
    operations = [
        migrations.CreateModel(
            name="ReviewConfirmation",
            fields=[
                ("id", models.UUIDField(default=sextans.common.Uuid7.new, editable=False, primary_key=True, serialize=False)),
                ("tenant_id", models.UUIDField()),
                ("interrupt_id", models.TextField(unique=True)),
                ("actor_kind", models.TextField(default="main_assistant")),
                ("actor_id", models.TextField(default="main")),
                ("run_id", models.TextField()),
                ("user_id", models.UUIDField()),
                ("reviews", models.JSONField(default=list)),
                ("version", models.PositiveIntegerField(default=1)),
                ("status", models.TextField(default="pending")),
                ("decided_by", models.UUIDField(blank=True, null=True)),
                ("decision", models.JSONField(blank=True, null=True)),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
                ("resume_run_id", models.TextField(blank=True, null=True)),
                ("created_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField()),
                ("session", models.ForeignKey(db_column="session_id", on_delete=django.db.models.deletion.CASCADE, to="session_db.session")),
            ],
            options={
                "db_table": "review_confirmation",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(status__in=["pending", "decided", "resolved", "cancelled"]), name="review_confirmation_status_valid"),
                    models.CheckConstraint(condition=models.Q(version__gte=1), name="review_confirmation_version_positive"),
                ],
                "indexes": [models.Index(fields=["session", "actor_id", "status"], name="review_gate_actor_status_idx")],
            },
        ),
    ]

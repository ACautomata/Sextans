from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("session_db", "0018_task_event_inbox")]

    operations = [
        migrations.RemoveConstraint(model_name="session", name="session_run_state_valid"),
        migrations.AddConstraint(
            model_name="session",
            constraint=models.CheckConstraint(
                condition=models.Q(run_state__in=["idle", "running", "interrupted", "waiting", "cancelled"]),
                name="session_run_state_valid",
            ),
        ),
        migrations.AddField(model_name="taskevent", name="published_at", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="session", name="waiting_for", field=models.JSONField(default=list)),
        migrations.AddField(model_name="inboxreceipt", name="claimed_at", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="inboxreceipt", name="claim_token", field=models.TextField(blank=True, null=True)),
        migrations.AddField(model_name="inboxreceipt", name="attempts", field=models.IntegerField(default=0)),
        migrations.CreateModel(
            name="TaskEventOutbox",
            fields=[
                ("id", models.UUIDField(primary_key=True, serialize=False)),
                ("tenant_id", models.UUIDField()),
                ("task", models.ForeignKey(db_column="task_id", on_delete=django.db.models.deletion.CASCADE, to="session_db.session")),
                ("event_type", models.TextField()),
                ("payload", models.JSONField(default=dict)),
                ("idempotency_key", models.TextField(unique=True)),
                ("created_at", models.DateTimeField()),
                ("published_at", models.DateTimeField(blank=True, null=True)),
                ("attempts", models.IntegerField(default=0)),
            ],
            options={"db_table": "task_event_outbox"},
        ),
    ]

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("session_db", "0017_artifact_revision")]

    operations = [
        migrations.CreateModel(
            name="TaskEvent",
            fields=[
                ("event_id", models.TextField(primary_key=True, serialize=False)),
                ("tenant_id", models.UUIDField()),
                ("actor_kind", models.TextField()),
                ("actor_id", models.TextField()),
                ("sequence", models.BigIntegerField()),
                ("causal_id", models.TextField(blank=True, null=True)),
                ("correlation_id", models.TextField()),
                ("occurred_at", models.DateTimeField()),
                ("schema_version", models.TextField(default="1")),
                ("event_type", models.TextField()),
                ("payload", models.JSONField(default=dict)),
                ("received_at", models.DateTimeField()),
                ("task", models.ForeignKey(db_column="task_id", on_delete=django.db.models.deletion.CASCADE, to="session_db.session")),
            ],
            options={"db_table": "task_event"},
        ),
        migrations.CreateModel(
            name="InboxReceipt",
            fields=[
                ("event", models.OneToOneField(db_column="event_id", on_delete=django.db.models.deletion.CASCADE, primary_key=True, serialize=False, to="session_db.taskevent")),
                ("tenant_id", models.UUIDField()),
                ("status", models.TextField(default="received")),
                ("received_at", models.DateTimeField()),
                ("processed_at", models.DateTimeField(blank=True, null=True)),
                ("task", models.ForeignKey(db_column="task_id", on_delete=django.db.models.deletion.CASCADE, to="session_db.session")),
            ],
            options={"db_table": "event_inbox"},
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.UniqueConstraint(fields=("task", "sequence"), name="task_event_sequence_unique"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(sequence__gte=1), name="task_event_sequence_positive"),
        ),
        migrations.AddConstraint(
            model_name="inboxreceipt",
            constraint=models.CheckConstraint(condition=models.Q(status__in=["received", "processing", "processed"]), name="inbox_status_valid"),
        ),
    ]

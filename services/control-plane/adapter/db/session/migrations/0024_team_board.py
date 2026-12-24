from django.db import migrations, models
import django.db.models.deletion
import sextans_common


class Migration(migrations.Migration):
    dependencies = [("session_db", "0023_raw_archive_actor_id")]
    operations = [
        migrations.CreateModel(name="TeamTask", fields=[
            ("id", models.UUIDField(default=sextans_common.Uuid7.new, editable=False, primary_key=True, serialize=False)),
            ("tenant_id", models.UUIDField()), ("user_id", models.UUIDField()),
            ("parent_task_id", models.UUIDField(blank=True, null=True)),
            ("title", models.TextField()), ("detail", models.TextField(default="")),
            ("creator_actor_id", models.TextField()), ("assignee_actor_id", models.TextField()),
            ("status", models.TextField(default="pending")), ("dependencies", models.JSONField(default=list)),
            ("result", models.TextField(blank=True, null=True)), ("blocked_reason", models.TextField(blank=True, null=True)),
            ("error", models.JSONField(blank=True, null=True)), ("record_refs", models.JSONField(default=list)),
            ("version", models.PositiveIntegerField(default=1)), ("idempotency_key", models.TextField()),
            ("tool_call_id", models.TextField(default="")), ("created_at", models.DateTimeField()), ("updated_at", models.DateTimeField()),
            ("research_task", models.ForeignKey(db_column="research_task_id", on_delete=django.db.models.deletion.CASCADE, to="session_db.session")),
        ], options={"db_table": "team_task"}),
        migrations.CreateModel(name="TeamMessage", fields=[
            ("id", models.UUIDField(default=sextans_common.Uuid7.new, editable=False, primary_key=True, serialize=False)),
            ("tenant_id", models.UUIDField()), ("user_id", models.UUIDField()),
            ("task_id", models.UUIDField()), ("sender_actor_id", models.TextField()), ("recipient_actor_id", models.TextField()),
            ("content", models.TextField()), ("causal_id", models.TextField(blank=True, null=True)), ("correlation_id", models.TextField()),
            ("record_refs", models.JSONField(default=list)), ("idempotency_key", models.TextField()), ("created_at", models.DateTimeField()),
            ("research_task", models.ForeignKey(db_column="research_task_id", on_delete=django.db.models.deletion.CASCADE, to="session_db.session")),
        ], options={"db_table": "team_message"}),
        migrations.AddConstraint(model_name="teamtask", constraint=models.UniqueConstraint(fields=("research_task", "idempotency_key"), name="team_task_idempotency_unique")),
        migrations.AddConstraint(model_name="teamtask", constraint=models.CheckConstraint(condition=models.Q(status__in=["pending", "ready", "executing", "blocked", "completed", "failed", "cancelled"]), name="team_task_status_valid")),
        migrations.AddConstraint(model_name="teamtask", constraint=models.CheckConstraint(condition=models.Q(version__gte=1), name="team_task_version_positive")),
        migrations.AddConstraint(model_name="teamtask", constraint=models.CheckConstraint(condition=~models.Q(id=models.F("parent_task_id")), name="team_task_no_self_parent")),
        migrations.AddConstraint(model_name="teammessage", constraint=models.UniqueConstraint(fields=("research_task", "sender_actor_id", "idempotency_key"), name="team_message_idempotency_unique")),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0020_merge_raw_archive_task_events")]

    operations = [
        migrations.AddIndex(
            model_name="taskeventoutbox",
            index=models.Index(
                fields=["published_at", "created_at"], name="task_outbox_pending_idx"
            ),
        ),
        migrations.RemoveConstraint(model_name="session", name="session_run_state_valid"),
        migrations.AddConstraint(
            model_name="session",
            constraint=models.CheckConstraint(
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
        ),
    ]

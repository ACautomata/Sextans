from django.db import migrations, models


class RunClaimedAtBackfill:
    """Backfills run_claimed_at for already-running sessions."""

    def backfill(self, apps, schema_editor):
        Session = apps.get_model("session_db", "Session")
        Session.objects.using(schema_editor.connection.alias).filter(
            run_state="running", run_claimed_at__isnull=True
        ).update(run_claimed_at=models.F("updated_at"))

    def clear(self, apps, schema_editor):
        pass


class Migration(migrations.Migration):

    dependencies = [
        ("session_db", "0012_audit_purge_function"),
    ]

    operations = [
        migrations.AddField(
            model_name="session",
            name="run_claimed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(
            RunClaimedAtBackfill().backfill,
            RunClaimedAtBackfill().clear,
        ),
    ]

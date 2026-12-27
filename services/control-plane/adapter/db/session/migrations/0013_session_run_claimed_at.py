from django.db import migrations, models


class RunClaimedAtBackfill:
    """Backfills run_claimed_at for already-running sessions.

    Reversing this migration is intentionally a no-op: this migration only fills the
    nullable column it adds in the same migration, and reversing AddField then drops that
    column. Clearing values during a reverse step would discard claims written later by
    newer application versions, so the reverse operation leaves rows untouched.
    """

    def backfill(self, apps, schema_editor):
        Session = apps.get_model("session_db", "Session")
        Session.objects.using(schema_editor.connection.alias).filter(
            run_state="running", run_claimed_at__isnull=True
        ).update(run_claimed_at=models.F("updated_at"))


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
            migrations.RunPython.noop,
        ),
    ]

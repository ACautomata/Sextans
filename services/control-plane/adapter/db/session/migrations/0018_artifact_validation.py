from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0017_artifact_revision")]

    @staticmethod
    def _unverify_existing_candidates(apps, schema_editor) -> None:
        table = schema_editor.quote_name("artifact")
        schema_editor.execute(
            f"UPDATE {table} SET validation_state = 'unverified' "
            "WHERE artifact_type IN ('molecule_candidates', 'formulation_candidates')"
        )

    operations = [
        migrations.AddField(
            model_name="artifact", name="validation_state",
            field=models.TextField(default="unverified"),
        ),
        migrations.AddField(
            model_name="artifact", name="validation_report",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="artifact",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    validation_state__in=["verified", "failed", "indeterminate", "unverified"]
                ),
                name="artifact_validation_state_valid",
            ),
        ),
        migrations.RunPython(_unverify_existing_candidates, migrations.RunPython.noop),
    ]

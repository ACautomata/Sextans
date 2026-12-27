from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0027_handoff_context_report")]
    operations = [
        migrations.AddField(
            model_name="session",
            name="last_run_id",
            field=models.TextField(blank=True, null=True),
        ),
    ]

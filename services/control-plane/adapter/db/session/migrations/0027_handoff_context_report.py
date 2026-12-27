from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0026_interruptresume_fingerprint")]
    operations = [
        migrations.AddField(
            model_name="handoffdocument",
            name="context_report",
            field=models.JSONField(default=dict),
        ),
    ]

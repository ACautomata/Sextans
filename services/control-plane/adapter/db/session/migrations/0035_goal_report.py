from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0034_goal")]
    operations = [
        migrations.AddField("goal", "progress", models.JSONField(default=list)),
        migrations.AddField("goal", "report", models.JSONField(default=dict)),
    ]

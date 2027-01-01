from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0036_goal_generation")]
    operations = [
        migrations.AddField("goal", "previous_objectives", models.JSONField(default=list)),
    ]

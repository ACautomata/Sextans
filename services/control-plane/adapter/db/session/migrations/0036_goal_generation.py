from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0035_goal_report")]
    operations = [
        migrations.AddField("teammate", "goal_id", models.UUIDField(null=True)),
        migrations.AddField("goal", "generation", models.PositiveIntegerField(default=0)),
    ]

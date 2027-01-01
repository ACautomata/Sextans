from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [("session_db", "0039_goal_safety")]
    operations = [
        migrations.AddField(
            "goalcall", "admitted_at", models.DateTimeField(default=timezone.now)
        ),
        migrations.AddField("goalcall", "missing_usage", models.BooleanField(default=False)),
    ]

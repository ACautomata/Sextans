from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0038_merge_goal_budget_revisions")]
    operations = [migrations.AddField("goal", "safety", models.JSONField(default=dict))]

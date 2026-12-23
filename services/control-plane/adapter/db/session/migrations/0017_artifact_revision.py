from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0016_research_task_kind")]

    operations = [
        migrations.AddField(model_name="artifact", name="refs", field=models.JSONField(default=list)),
        migrations.AddField(model_name="artifact", name="revision", field=models.PositiveIntegerField(default=1)),
        migrations.AddField(
            model_name="artifact",
            name="supersedes_artifact_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="artifact",
            constraint=models.CheckConstraint(
                condition=models.Q(revision__gte=1), name="artifact_revision_positive"
            ),
        ),
    ]

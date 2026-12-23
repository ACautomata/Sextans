from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0015_interrupt_resume")]

    operations = [
        migrations.AddField(
            model_name="session",
            name="kind",
            field=models.TextField(default="legacy_stage"),
        ),
        migrations.AlterField(
            model_name="session",
            name="stage",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.RemoveConstraint(model_name="session", name="session_stage_valid"),
        migrations.AddConstraint(
            model_name="session",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(kind="research_task", stage__isnull=True)
                    | models.Q(
                        kind="legacy_stage",
                        stage__in=["molecule", "formulation", "material"],
                    )
                ),
                name="session_kind_stage_valid",
            ),
        ),
    ]

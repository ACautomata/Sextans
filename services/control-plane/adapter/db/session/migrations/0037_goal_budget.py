from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0036_goal_generation")]
    operations = [
        migrations.AddField("goal", "budget", models.PositiveBigIntegerField(null=True)),
        migrations.AddField("goal", "used", models.PositiveBigIntegerField(default=0)),
        migrations.CreateModel(
            name="GoalCall",
            fields=[
                ("id", models.BigAutoField(
                    auto_created=True, primary_key=True, serialize=False, verbose_name="ID",
                )),
                ("call_id", models.UUIDField()),
                ("run_id", models.TextField()),
                ("actor_id", models.TextField()),
                ("tokens", models.PositiveBigIntegerField(null=True)),
                ("goal", models.ForeignKey(on_delete=models.CASCADE, to="session_db.goal")),
            ],
            options={
                "db_table": "goal_call",
                "constraints": [
                    models.UniqueConstraint(fields=["goal", "call_id"], name="goal_call_unique")
                ],
            },
        ),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0031_numerical_planning_roles")]
    operations = [
        migrations.RemoveConstraint(
            model_name="artifact",
            name="artifact_type_valid",
        ),
        migrations.AddConstraint(
            model_name="artifact",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    artifact_type__in=[
                        "molecule_candidates",
                        "formulation_candidates",
                        "evidence_list",
                        "experiment_plan",
                        "experiment_planning_report",
                    ]
                ),
                name="artifact_type_valid",
            ),
        ),
    ]

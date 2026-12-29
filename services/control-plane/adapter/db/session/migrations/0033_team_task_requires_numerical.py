from django.db import migrations, models

GRANT_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        IF to_regnamespace('session') IS NOT NULL
           AND to_regclass('session.team_task') IS NOT NULL THEN
            GRANT USAGE ON SCHEMA session TO agent_runtime;
            GRANT SELECT ON session.team_task TO agent_runtime;
        END IF;
    END IF;
END $$;
"""

REVERSE_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        IF to_regclass('session.team_task') IS NOT NULL THEN
            REVOKE SELECT ON session.team_task FROM agent_runtime;
        END IF;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("session_db", "0032_experiment_planning_report_type")]
    operations = [
        migrations.AddField(
            model_name="teamtask",
            name="requires_numerical",
            field=models.BooleanField(default=False),
        ),
        migrations.RunSQL(GRANT_SQL, reverse_sql=REVERSE_SQL),
    ]

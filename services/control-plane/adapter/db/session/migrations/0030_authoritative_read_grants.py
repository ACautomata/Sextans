from django.db import migrations

GRANT_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA session TO agent_runtime;
        GRANT SELECT ON session.tool_call, session.artifact, session.session TO agent_runtime;
    END IF;
END $$;
"""

REVERSE_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        REVOKE SELECT ON session.tool_call, session.artifact, session.session FROM agent_runtime;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("session_db", "0029_runtime_least_privilege_grants")]
    operations = [migrations.RunSQL(GRANT_SQL, reverse_sql=REVERSE_SQL)]

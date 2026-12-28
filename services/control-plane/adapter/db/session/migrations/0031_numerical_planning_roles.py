from django.db import migrations

ROLES_AND_GRANTS_SQL = """
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = current_user AND (rolsuper OR rolcreaterole)
    ) THEN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_numerics') THEN
            CREATE ROLE mcp_numerics NOINHERIT LOGIN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning') THEN
            CREATE ROLE mcp_planning NOINHERIT LOGIN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning_read') THEN
            CREATE ROLE mcp_planning_read NOLOGIN;
        END IF;
        ALTER ROLE mcp_numerics NOINHERIT;
        ALTER ROLE mcp_planning NOINHERIT;
        GRANT mcp_planning_read TO mcp_planning;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning_read') THEN
        IF to_regnamespace('session') IS NOT NULL THEN
            GRANT USAGE ON SCHEMA session TO mcp_planning_read;
        END IF;
        IF to_regclass('session.tool_call') IS NOT NULL THEN
            GRANT SELECT ON session.tool_call TO mcp_planning_read;
        END IF;
    END IF;
END $$;
"""

REVERSE_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning_read') THEN
        IF to_regclass('session.tool_call') IS NOT NULL THEN
            REVOKE SELECT ON session.tool_call FROM mcp_planning_read;
        END IF;
        IF to_regnamespace('session') IS NOT NULL THEN
            REVOKE USAGE ON SCHEMA session FROM mcp_planning_read;
        END IF;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("session_db", "0030_authoritative_read_grants")]
    operations = [
        migrations.RunSQL(ROLES_AND_GRANTS_SQL, reverse_sql=REVERSE_SQL),
    ]

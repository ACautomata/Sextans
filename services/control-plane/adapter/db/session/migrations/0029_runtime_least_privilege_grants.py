from django.db import migrations

CROSS_SCHEMA_GRANTS_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA session TO agent_runtime;
        REVOKE DELETE, UPDATE, TRUNCATE, TRIGGER ON ALL TABLES IN SCHEMA session FROM agent_runtime;
        GRANT SELECT, INSERT ON session.raw_archive_record TO agent_runtime;
        GRANT EXECUTE ON FUNCTION session.complete_raw_archive_record(uuid) TO agent_runtime;
        REVOKE ALL ON SCHEMA identity FROM agent_runtime;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory') THEN
        GRANT USAGE ON SCHEMA identity, session TO mcp_memory;
        IF to_regclass('identity.user') IS NOT NULL THEN
            EXECUTE 'GRANT SELECT ON identity.user TO mcp_memory';
        END IF;
        IF to_regclass('session.session') IS NOT NULL THEN
            EXECUTE 'GRANT SELECT ON session.session TO mcp_memory';
        END IF;
        IF to_regclass('session.raw_archive_record') IS NOT NULL THEN
            EXECUTE 'GRANT SELECT ON session.raw_archive_record TO mcp_memory';
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory_read') THEN
        REVOKE ALL ON session.raw_archive_record FROM mcp_memory_read;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'control_plane') THEN
        GRANT UPDATE ON session.raw_archive_record TO control_plane;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("session_db", "0028_session_last_run_id")]
    operations = [
        migrations.RunSQL(
            sql=CROSS_SCHEMA_GRANTS_SQL,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]

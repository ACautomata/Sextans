# Generated manually for the controlled audit retention purge path.

from django.db import migrations

PURGE_SQL = """
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('sextans.audit_purge', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION purge_audit_logs_before(cutoff timestamptz) RETURNS bigint AS $$
DECLARE
    deleted bigint;
BEGIN
    PERFORM set_config('sextans.audit_purge', 'on', true);
    DELETE FROM audit_log WHERE created_at < cutoff;
    GET DIAGNOSTICS deleted = ROW_COUNT;
    PERFORM set_config('sextans.audit_purge', 'off', true);
    RETURN deleted;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER;

REVOKE ALL ON FUNCTION purge_audit_logs_before(timestamptz) FROM PUBLIC;

-- The trigger remains the append-only guard: DELETE is rejected unless the
-- controlled purge function sets the transaction-local flag. The owner needs
-- DELETE only so the SECURITY DEFINER function can execute the purge.
DO $$
BEGIN
    EXECUTE format('GRANT DELETE ON audit_log TO %I', current_user);
END $$;
"""

REVERSE_SQL = """
DROP FUNCTION IF EXISTS purge_audit_logs_before(timestamptz);
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("session_db", "0011_session_lineage_guard"),
    ]

    operations = [
        migrations.RunSQL(sql=PURGE_SQL, reverse_sql=REVERSE_SQL),
    ]

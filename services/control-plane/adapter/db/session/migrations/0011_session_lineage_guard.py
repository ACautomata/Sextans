# Generated manually for session lineage cycle prevention and depth validation.

from django.db import migrations

LINEAGE_GUARD_SQL = """
CREATE OR REPLACE FUNCTION session_lineage_guard() RETURNS trigger AS $$
DECLARE
    parent_depth smallint;
    ancestor uuid;
BEGIN
    IF NEW.parent_session_id IS NULL THEN
        IF NEW.depth <> 0 THEN
            RAISE EXCEPTION 'root session depth must be 0'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.parent_session_id = NEW.id THEN
        RAISE EXCEPTION 'session cannot be its own parent'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT depth INTO parent_depth
    FROM session
    WHERE id = NEW.parent_session_id AND tenant_id = NEW.tenant_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'parent session not found in tenant'
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF NEW.depth <> parent_depth + 1 THEN
        RAISE EXCEPTION 'session depth must equal parent depth + 1'
            USING ERRCODE = 'check_violation';
    END IF;
    WITH RECURSIVE ancestors(id, parent_session_id, path) AS (
        SELECT id, parent_session_id, ARRAY[id]
        FROM session
        WHERE id = NEW.parent_session_id AND tenant_id = NEW.tenant_id
        UNION ALL
        SELECT s.id, s.parent_session_id, ancestors.path || s.id
        FROM session s
        JOIN ancestors ON s.id = ancestors.parent_session_id
        WHERE s.tenant_id = NEW.tenant_id AND NOT s.id = ANY(ancestors.path)
    )
    SELECT id INTO ancestor FROM ancestors WHERE id = NEW.id LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'session lineage cycle detected'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER session_lineage_guard_trigger
BEFORE INSERT OR UPDATE OF parent_session_id, depth, tenant_id ON session
FOR EACH ROW EXECUTE FUNCTION session_lineage_guard();
"""

REVERSE_SQL = """
DROP TRIGGER IF EXISTS session_lineage_guard_trigger ON session;
DROP FUNCTION IF EXISTS session_lineage_guard();
"""


class Migration(migrations.Migration):

    dependencies = [
        ("session_db", "0010_handoff_document_schema_version"),
    ]

    operations = [
        migrations.RunSQL(sql=LINEAGE_GUARD_SQL, reverse_sql=REVERSE_SQL),
    ]

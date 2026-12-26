import django.contrib.postgres.fields
import sextans.common
from django.db import migrations, models

APPEND_ONLY_SQL = """
CREATE FUNCTION raw_archive_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NOT OLD.complete AND NEW.complete
       AND NEW.completed_at IS NOT NULL AND NEW.integrity IN ('complete', 'limited') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'raw_archive_record is append-only' USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER raw_archive_no_update_delete
BEFORE UPDATE OR DELETE ON raw_archive_record
FOR EACH ROW EXECUTE FUNCTION raw_archive_append_only();
CREATE FUNCTION raw_archive_complete_guard() RETURNS trigger AS $$
BEGIN
    IF OLD.complete OR NEW.id <> OLD.id OR NEW.tenant_id <> OLD.tenant_id
       OR NEW.session_id <> OLD.session_id OR NEW.sequence <> OLD.sequence
       OR NEW.sha256 <> OLD.sha256 OR NEW.byte_length <> OLD.byte_length
       OR NEW.object_key IS DISTINCT FROM OLD.object_key
       OR NEW.staging_key IS DISTINCT FROM OLD.staging_key
       OR NEW.payload_text IS DISTINCT FROM OLD.payload_text
       OR NEW.payload_json IS DISTINCT FROM OLD.payload_json
       OR NEW.source IS DISTINCT FROM OLD.source OR NEW.run_id IS DISTINCT FROM OLD.run_id
       OR NEW.kind IS DISTINCT FROM OLD.kind OR NEW.record_refs IS DISTINCT FROM OLD.record_refs
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'only pending archive completion is mutable'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT NEW.complete OR NEW.completed_at IS NULL OR NEW.integrity NOT IN ('complete', 'limited') THEN
        RAISE EXCEPTION 'archive completion requires a marker and declared integrity'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER raw_archive_complete_once
BEFORE UPDATE ON raw_archive_record
FOR EACH ROW EXECUTE FUNCTION raw_archive_complete_guard();
CREATE FUNCTION complete_raw_archive_record(record_id uuid) RETURNS raw_archive_record AS $$
    UPDATE raw_archive_record
    SET complete = TRUE, completed_at = statement_timestamp(),
        integrity = CASE WHEN source = 'raw_runtime' THEN 'complete' ELSE 'limited' END
    WHERE id = record_id AND complete = FALSE RETURNING *;
$$ LANGUAGE sql SECURITY DEFINER SET search_path = session, pg_catalog;
REVOKE ALL ON FUNCTION complete_raw_archive_record(uuid) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'control_plane') THEN
        REVOKE UPDATE, DELETE ON raw_archive_record FROM control_plane;
        GRANT INSERT, SELECT ON raw_archive_record TO control_plane;
        GRANT EXECUTE ON FUNCTION complete_raw_archive_record(uuid) TO control_plane;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA session TO agent_runtime;
        REVOKE UPDATE, DELETE ON raw_archive_record FROM agent_runtime;
        GRANT INSERT, SELECT ON raw_archive_record TO agent_runtime;
        GRANT EXECUTE ON FUNCTION complete_raw_archive_record(uuid) TO agent_runtime;
    END IF;
END $$;
"""

REVERSE_SQL = """
DROP FUNCTION IF EXISTS complete_raw_archive_record(uuid);
DROP TRIGGER IF EXISTS raw_archive_complete_once ON raw_archive_record;
DROP FUNCTION IF EXISTS raw_archive_complete_guard();
DROP TRIGGER IF EXISTS raw_archive_no_update_delete ON raw_archive_record;
DROP FUNCTION IF EXISTS raw_archive_append_only();
"""


class Migration(migrations.Migration):
    dependencies = [("session_db", "0017_artifact_revision")]
    operations = [
        migrations.CreateModel(
            name="RawArchiveRecord",
            fields=[
                ("id", models.UUIDField(default=sextans.common.Uuid7.new, editable=False, primary_key=True, serialize=False)),
                ("tenant_id", models.UUIDField()), ("user_id", models.UUIDField()),
                ("session_id", models.UUIDField()), ("run_id", models.TextField()),
                ("sequence", models.BigIntegerField()),
                ("actor_kind", models.TextField(default="main_assistant")),
                ("role", models.TextField(default="member")), ("kind", models.TextField()),
                ("payload_json", models.JSONField(blank=True, null=True)),
                ("payload_text", models.TextField(blank=True, null=True)),
                ("object_key", models.TextField(blank=True, null=True)),
                ("staging_key", models.TextField(blank=True, null=True)),
                ("sha256", models.CharField(max_length=64)), ("byte_length", models.BigIntegerField()),
                ("source", models.TextField(default="raw_runtime")),
                ("complete", models.BooleanField(default=False)),
                ("integrity", models.TextField(default="pending")),
                ("staged_at", models.DateTimeField()),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField()),
                ("correlation_id", models.TextField(blank=True, null=True)),
                ("causation_id", models.TextField(blank=True, null=True)),
                ("record_refs", django.contrib.postgres.fields.ArrayField(base_field=models.UUIDField(), default=list, size=None)),
            ],
            options={"db_table": "raw_archive_record"},
        ),
        migrations.AddIndex(model_name="rawarchiverecord", index=models.Index(fields=["tenant_id", "session_id", "sequence"], name="raw_archive_scope_seq_idx")),
        migrations.AddIndex(model_name="rawarchiverecord", index=models.Index(fields=["tenant_id", "object_key"], name="raw_archive_object_idx")),
        migrations.AddConstraint(model_name="rawarchiverecord", constraint=models.UniqueConstraint(fields=("session_id", "sequence"), name="raw_archive_session_seq_unique")),
        migrations.AddConstraint(model_name="rawarchiverecord", constraint=models.CheckConstraint(condition=models.Q(sequence__gte=1), name="raw_archive_seq_positive")),
        migrations.AddConstraint(model_name="rawarchiverecord", constraint=models.CheckConstraint(condition=models.Q(sha256__regex=r"^[0-9a-f]{64}$"), name="raw_archive_sha256_format")),
        migrations.AddConstraint(model_name="rawarchiverecord", constraint=models.CheckConstraint(condition=models.Q(source__in=["raw_runtime", "historical_checkpoint", "historical_message"]), name="raw_archive_source_valid")),
        migrations.AddConstraint(model_name="rawarchiverecord", constraint=models.CheckConstraint(condition=models.Q(integrity__in=["pending", "complete", "limited"]), name="raw_archive_integrity_valid")),
        migrations.AddConstraint(model_name="rawarchiverecord", constraint=models.CheckConstraint(condition=models.Q(complete=False) | models.Q(completed_at__isnull=False), name="raw_archive_completion_marker")),
        migrations.RunSQL(APPEND_ONLY_SQL, reverse_sql=REVERSE_SQL),
    ]

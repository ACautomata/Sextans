from django.db import migrations

FORWARD_SQL = """
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX IF NOT EXISTS raw_archive_search_trgm_gin
    ON session.raw_archive_search_entry USING gin (content_text gin_trgm_ops);
"""

REVERSE_SQL = """
DROP INDEX IF EXISTS session.raw_archive_search_trgm_gin;
"""


class Migration(migrations.Migration):
    dependencies = [("session_db", "0031_raw_archive_search")]
    operations = [migrations.RunSQL(FORWARD_SQL, reverse_sql=REVERSE_SQL)]

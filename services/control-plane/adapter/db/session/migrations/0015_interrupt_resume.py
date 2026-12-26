# Generated for review fix #65 (idempotent resume receipt).

from django.db import migrations, models
import django.db.models.deletion
from sextans.common import Uuid7


class Migration(migrations.Migration):

    dependencies = [
        ("session_db", "0014_handoff_idempotency_scope_to_session"),
    ]

    operations = [
        migrations.CreateModel(
            name="InterruptResume",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=Uuid7.new, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("tenant_id", models.UUIDField()),
                ("interrupt_id", models.TextField()),
                ("idempotency_key", models.TextField()),
                ("run_id", models.TextField()),
                ("created_at", models.DateTimeField()),
                (
                    "session",
                    models.ForeignKey(
                        db_column="session_id",
                        on_delete=django.db.models.deletion.CASCADE,
                        to="session_db.session",
                    ),
                ),
            ],
            options={
                "db_table": "interrupt_resume",
                "app_label": "session_db",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("session", "idempotency_key"),
                        name="interrupt_resume_session_key_unique",
                    )
                ],
            },
        ),
    ]

# Generated manually for ticket #66 (idempotency key scoped to tenant + from_session).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("session_db", "0013_session_run_claimed_at"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="handoffdocument",
            name="handoff_tenant_idempotency_unique",
        ),
        migrations.AddConstraint(
            model_name="handoffdocument",
            constraint=models.UniqueConstraint(
                condition=models.Q(idempotency_key__isnull=False),
                fields=("tenant_id", "from_session_id", "idempotency_key"),
                name="handoff_tenant_session_idempotency_unique",
            ),
        ),
    ]

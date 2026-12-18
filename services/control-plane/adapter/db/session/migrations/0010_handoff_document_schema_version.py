# Generated manually for handoff document schema version.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("session_db", "0009_handoff_outbox"),
    ]

    operations = [
        migrations.AddField(
            model_name="handoffdocument",
            name="schema_version",
            field=models.TextField(default="1"),
        ),
    ]

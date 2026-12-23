from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0022_teammate")]

    operations = [
        migrations.AddField(
            model_name="rawarchiverecord",
            name="actor_id",
            field=models.TextField(default="main"),
        ),
    ]

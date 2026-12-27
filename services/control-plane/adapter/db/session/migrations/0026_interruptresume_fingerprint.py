from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("session_db", "0025_reviewconfirmation")]
    operations = [
        migrations.AddField(
            model_name="interruptresume",
            name="fingerprint",
            field=models.CharField(max_length=64, null=True),
        ),
    ]

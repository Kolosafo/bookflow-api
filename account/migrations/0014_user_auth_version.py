from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("account", "0013_otpservice_expiry_attempts")]
    operations = [
        migrations.AddField(
            model_name="user", name="auth_version",
            field=models.PositiveIntegerField(default=0),
        ),
    ]

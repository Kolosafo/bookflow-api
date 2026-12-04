from django.db import migrations, models
import account.utils


class Migration(migrations.Migration):
    dependencies = [("account", "0012_user_google_user_id")]
    operations = [
        migrations.AddField(
            model_name="otpservice", name="expires_at",
            field=models.DateTimeField(default=account.utils.otp_expiry),
        ),
        migrations.AddField(
            model_name="otpservice", name="attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
    ]

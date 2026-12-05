from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("account", "0011_user_apple_user_id_user_is_apple_signin")]
    operations = [
        migrations.AddField(
            model_name="user",
            name="google_user_id",
            field=models.CharField(blank=True, max_length=255, null=True, unique=True),
        ),
    ]

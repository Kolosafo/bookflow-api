from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("account", "0014_user_auth_version")]
    operations = [
        migrations.AddField(
            model_name="supportmessage",
            name="user",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name="support_messages", to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="supportmessage", name="request_kind",
            field=models.CharField(choices=[('support', 'Support or AI report'), ('account_deletion', 'Account deletion follow-up')],
                                   default='support', editable=False, max_length=30),
        ),
        migrations.AddField(
            model_name="supportmessage", name="account_reference",
            field=models.CharField(blank=True, editable=False, max_length=100, null=True),
        ),
        migrations.AddField(
            model_name="supportmessage", name="retention_started_at",
            field=models.DateTimeField(default=django.utils.timezone.now, editable=False),
        ),
        migrations.AddField(
            model_name="supportmessage", name="completed_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
    ]

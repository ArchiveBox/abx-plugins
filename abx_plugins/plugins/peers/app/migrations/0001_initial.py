from django.conf import settings
from django.db import migrations, models
from django.db.models import CASCADE, SET_NULL, OneToOneField
from signal_webhooks.fields import TokenField

statuses = [("incoming", "Incoming"), ("sent", "Sent"), ("connected", "Connected")]
user = OneToOneField(settings.AUTH_USER_MODEL, CASCADE, related_name="+")
folder = OneToOneField("core.folder", SET_NULL, null=True, related_name="+")
key = TokenField(max_length=256, blank=True, editable=False)
identifier = models.UUIDField(primary_key=True, editable=False, serialize=False)


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("core", "0073_share_invitation"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="Peer",
            fields=[
                ("id", identifier),
                ("name", models.CharField(max_length=253)),
                ("version", models.CharField(max_length=48)),
                ("status", models.CharField(max_length=10, choices=statuses)),
                ("user", user),
                ("folder", folder),
                ("api_key", key),
                ("addresses", models.JSONField(default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("modified_at", models.DateTimeField(auto_now=True)),
                ("last_seen", models.DateTimeField(null=True)),
            ],
        ),
    ]

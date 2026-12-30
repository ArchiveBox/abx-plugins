from uuid import NAMESPACE_URL, uuid5

from django.conf import settings
from django.db import migrations, models

# Public catalogs never participate in a reciprocal grant. Seed only endpoints,
# with stable IDs so rollback cannot delete a user's similarly named server.
PEERS = {
    "archiveorg": "https://archive.org",
    "ghostarchive": "https://ghostarchive.org",
    "arquivo": "https://arquivo.pt",
    "archivetoday": "https://archive.today",
    "bittorrent": "http://bt1.archive.org:6969/announce",
}


def seed(apps, schema_editor):
    peers = apps.get_model("abx_peers", "Peer").objects.using(
        schema_editor.connection.alias,
    )
    for adapter, url in PEERS.items():
        peers.create(
            id=uuid5(NAMESPACE_URL, url),
            name=url.split("/")[2].split(":")[0],
            adapter=adapter,
            addresses=[url],
            status="available",
            api_key="",
            version="",
        )


def unseed(apps, schema_editor):
    peers = apps.get_model("abx_peers", "Peer").objects.using(
        schema_editor.connection.alias,
    )
    ids = [uuid5(NAMESPACE_URL, url) for url in PEERS.values()]
    if peers.filter(user=None).exclude(pk__in=ids).exists():
        raise RuntimeError("Remove custom trackers before reverting public peers.")
    peers.filter(pk__in=ids, user=None).delete()


class Migration(migrations.Migration):
    dependencies = [("abx_peers", "0001_initial")]
    operations = [
        migrations.AddField(
            "peer",
            "adapter",
            models.CharField(max_length=32, default="archivebox"),
        ),
        migrations.AddField(
            "peer",
            "catalog_url",
            models.URLField(max_length=2048, blank=True),
        ),
        migrations.AlterField(
            "peer",
            "user",
            models.OneToOneField(
                str(settings.AUTH_USER_MODEL),
                models.CASCADE,
                related_name="+",
                null=True,
            ),
        ),
        migrations.AlterField(
            "peer",
            "status",
            models.CharField(
                max_length=10,
                choices=[
                    ("available", "Available"),
                    ("incoming", "Incoming"),
                    ("sent", "Sent"),
                    ("connected", "Connected"),
                ],
            ),
        ),
        migrations.RunPython(seed, unseed),
    ]

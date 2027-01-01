"""Keep the recorded migration without installing the old tag rule."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0010_tag_blocked_snapshots")]
    operations = []

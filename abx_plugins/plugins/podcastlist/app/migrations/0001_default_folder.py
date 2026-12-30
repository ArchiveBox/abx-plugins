"""Install the viewer's default folder once, preserving edited folders."""

from django.db import migrations

from abx_plugins.plugins.base.django import create_media_folder

from abx_plugins.plugins.podcastlist.app import MEDIA_FOLDER


def create_folder(apps, schema_editor):
    create_media_folder(apps, schema_editor, MEDIA_FOLDER)


class Migration(migrations.Migration):
    dependencies = [("core", "0072_folder_permissions")]
    # Reversal cannot distinguish a personal replacement from our original.
    operations = [migrations.RunPython(create_folder, migrations.RunPython.noop)]

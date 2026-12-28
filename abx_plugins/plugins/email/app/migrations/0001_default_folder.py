"""Install the viewer's default folder once, preserving edited folders."""

from django.db import migrations

from abx_plugins.plugins.base.django import create_media_folder, update_media_folder

from abx_plugins.plugins.email.app import MEDIA_FOLDER


def create_folder(apps, schema_editor):
    # Revise only the original unedited query, keeping user changes intact.
    folders = apps.get_model("core", "Folder").objects.using(
        schema_editor.connection.alias,
    )
    previous = {
        **MEDIA_FOLDER,
        "rules": {
            "query": "domain:mail OR plugins:email OR plugins:calendar OR url:calendar",
        },
    }
    update_media_folder(folders, previous, rules=MEDIA_FOLDER["rules"])
    create_media_folder(apps, schema_editor, MEDIA_FOLDER)


class Migration(migrations.Migration):
    dependencies = [("core", "0072_folder_permissions")]
    # Reversal cannot distinguish a personal replacement from our original.
    operations = [migrations.RunPython(create_folder, migrations.RunPython.noop)]

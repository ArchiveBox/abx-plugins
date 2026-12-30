"""Install this plugin's URL exclusions once per collection."""

from django.db import migrations

from abx_plugins.plugins.base.django import migrate_exclusions

from abx_plugins.plugins.papersdl.app import EXCLUSIONS


def create_rules(apps, schema_editor):
    migrate_exclusions(apps, schema_editor, EXCLUSIONS)


def remove_rules(apps, schema_editor):
    migrate_exclusions(apps, schema_editor, EXCLUSIONS, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("api", "0009_default_url_rules")]
    operations = [migrations.RunPython(create_rules, remove_rules)]

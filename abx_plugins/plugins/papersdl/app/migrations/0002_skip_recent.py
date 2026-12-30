"""Install the plugin's editable rule once per collection."""

from functools import partial

from django.db import migrations

from abx_plugins.plugins.base.django import migrate_rule

from abx_plugins.plugins.papersdl.app.fixtures import DEFAULTS, NAME, PK

rule = partial(migrate_rule, pk=PK, name=NAME, defaults=DEFAULTS)


class Migration(migrations.Migration):
    dependencies = [
        ("abx_papersdl", "0001_default_rules"),
        ("api", "0009_default_url_rules"),
    ]
    operations = [migrations.RunPython(rule, partial(rule, reverse=True))]

"""Install the plugin's editable rule once per collection."""

from functools import partial

from django.db import migrations

from abx_plugins.plugins.base.django import migrate_rule

from abx_plugins.plugins.citationgraph.app.fixtures import DEFAULTS, NAME, PK

rule = partial(migrate_rule, pk=PK, name=NAME, defaults=DEFAULTS)


class Migration(migrations.Migration):
    dependencies = [("api", "0009_default_url_rules")]
    operations = [migrations.RunPython(rule, partial(rule, reverse=True))]

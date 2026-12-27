"""Seed the optional WhoSampled rule once per collection."""

from django.db import migrations

from abx_plugins.plugins.base.django import rule_fields

from abx_plugins.plugins.whosampled.app.fixtures import DEFAULTS, PK


def create_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # Preserve both renamed defaults and local rules with the same name.
    if (
        not rules.filter(pk=PK).exists()
        and not rules.filter(name=DEFAULTS["name"]).exists()
    ):
        rules.create(pk=PK, **DEFAULTS)


def remove_rule(apps, schema_editor):
    # Rolling back must preserve edits and delivery history.
    apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias).filter(
        pk=PK,
        num_uses_succeeded=0,
        num_uses_failed=0,
        last_response="",
        last_success=None,
        last_failure=None,
        **rule_fields(DEFAULTS),
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("api", "0009_default_url_rules")]
    operations = [migrations.RunPython(create_rule, remove_rule)]

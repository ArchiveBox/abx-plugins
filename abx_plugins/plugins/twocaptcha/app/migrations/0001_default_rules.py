"""Seed the 2Captcha rules once per collection."""

from django.db import migrations

from abx_plugins.plugins.base.django import rule_fields

from ..fixtures import TAG_RULES


def create_rules(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    for pk, fields in TAG_RULES.items():
        # Renamed defaults keep their UUID. A local rule with the same name
        # must neither be claimed by the plugin nor get a duplicate.
        if (
            not rules.filter(pk=pk).exists()
            and not rules.filter(name=fields["name"]).exists()
        ):
            rules.create(pk=pk, **fields)


def remove_rules(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    for pk, fields in TAG_RULES.items():
        # Rollback must preserve edited rows and their delivery history.
        rules.filter(
            pk=pk,
            num_uses_succeeded=0,
            num_uses_failed=0,
            last_response="",
            last_success=None,
            last_failure=None,
            **rule_fields(fields),
        ).delete()


class Migration(migrations.Migration):
    dependencies = [("api", "0009_default_url_rules")]
    operations = [migrations.RunPython(create_rules, remove_rules)]

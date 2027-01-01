"""Retain activity and edits when retiring the former default."""

from hashlib import sha256
import json

from django.db import migrations

from abx_plugins.plugins.base.django import rule_id, update_rule


def retire_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    name = "🏷️ Tag-blocked-snapshots"
    pk = rule_id(name)
    actions = rules.filter(pk=pk).values_list("actions", flat=True).first()
    # Match the exact shipped actions without retaining the old expression.
    if (
        actions
        and sha256(json.dumps(actions, sort_keys=True).encode()).hexdigest()
        == "e970d4bf08a8d8228a96fd90d61150cddce2988956d3c281c8d9d5e98720bfb5"
    ):
        update_rule(
            rules,
            pk,
            dict(
                name=name,
                enabled=True,
                ref="archivebox.core.models.Snapshot",
                signal="CAPTURE_COMPLETED",
                actions=actions,
            ),
            enabled=False,
        )


class Migration(migrations.Migration):
    dependencies = [("abx_chrome", "0001_default_rules")]
    operations = [migrations.RunPython(retire_rule, migrations.RunPython.noop)]

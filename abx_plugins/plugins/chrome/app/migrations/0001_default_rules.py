"""Install an editable rule for future captures without scanning existing snapshots."""

from django.db import migrations

from abx_plugins.plugins.chrome.app.fixtures import DEFAULTS, NAME, PK


def create_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # Upgrades and fresh installs both get this rule once. Respect renamed
    # fixtures and same-name rules here, and leave later deletions alone.
    if not rules.filter(pk=PK).exists():
        rules.get_or_create(name=NAME, defaults={"pk": PK, **DEFAULTS})


def remove_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # A rollback must preserve operator edits, delivery history and assigned tags.
    rules.filter(
        pk=PK,
        name=NAME,
        position=0,
        stop_processing=False,
        stop_on_failure=True,
        endpoint="",
        auth_token="",
        headers={},
        keep_last_response=False,
        num_uses_succeeded=0,
        num_uses_failed=0,
        last_response="",
        last_success=None,
        last_failure=None,
        folder_id=None,
        any_folder=False,
        relationship="",
        **DEFAULTS,
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("api", "0010_tag_blocked_snapshots")]
    operations = [migrations.RunPython(create_rule, remove_rule)]

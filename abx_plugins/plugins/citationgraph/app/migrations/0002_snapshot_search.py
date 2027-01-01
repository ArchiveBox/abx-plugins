from functools import partial

from django.db import migrations

from abx_plugins.plugins.base.django import migrate_rule_actions
from abx_plugins.plugins.citationgraph.app.fixtures import DEFAULTS, PK

# Fresh installs already use DEFAULTS. Reversing this update must leave
# those defaults intact for the original install migration to remove.
update_search = partial(
    migrate_rule_actions,
    pk=PK,
    defaults=DEFAULTS,
    previous={
        "ref": "archivebox.core.models.Snapshot",
        "actions": [
            {
                "type": "search",
                "query": "plugin:citationgraph status:succeeded end_ts__past_days:90",
            },
            {"type": "disable_plugins", "disable_plugins": ["citationgraph"]},
        ],
    },
)


class Migration(migrations.Migration):
    dependencies = [("abx_citationgraph", "0001_default_rules")]
    operations = [migrations.RunPython(update_search, migrations.RunPython.noop)]

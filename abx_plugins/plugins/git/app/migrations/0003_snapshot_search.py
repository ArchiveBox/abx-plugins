from functools import partial

from django.db import migrations

from abx_plugins.plugins.base.django import migrate_rule_actions
from abx_plugins.plugins.git.app.fixtures import DEFAULTS, PK

# Fresh installs already use DEFAULTS. Reversing this update must leave
# those defaults intact for the original install migration to remove.
update_search = partial(
    migrate_rule_actions,
    pk=PK,
    defaults=DEFAULTS,
    previous={
        "ref": "archivebox.core.models.ArchiveResult",
        "actions": [
            {
                "type": "search",
                "query": "plugin:git status:noresults output_json__has_key:repo_url",
            },
            {
                "type": "new_crawl",
                "url": "{{output_json.repo_url}}",
                "max_depth": 0,
                "only_new": True,
            },
        ],
    },
)


class Migration(migrations.Migration):
    dependencies = [("abx_git", "0002_default_rules")]
    operations = [migrations.RunPython(update_search, migrations.RunPython.noop)]

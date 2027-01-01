"""Capture a repository homepage once when a subpage is archived."""

from abx_plugins.plugins.base.django import rule_id

NAME = "Capture-repository-homepage"
PK = rule_id(NAME)
DEFAULTS = {
    "ref": "archivebox.core.models.Snapshot",
    "signal": "CAPTURE_COMPLETED",
    "enabled": True,
    "actions": [
        {
            "type": "search",
            "query": "archiveresult__git__noresults__output_json__has_key:repo_url",
        },
        {
            "type": "new_crawl",
            "url": "{{output_json.git.repo_url}}",
            "max_depth": 0,
            "only_new": True,
        },
    ],
}

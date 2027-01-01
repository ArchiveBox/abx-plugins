"""Skip recent successful captures of the same URL."""

from abx_plugins.plugins.base.django import rule_id

NAME = "Skip-recent-papersdl"
PK = rule_id(NAME)
DEFAULTS = {
    "ref": "archivebox.core.models.Snapshot",
    "signal": "BEFORE_CAPTURE",
    "enabled": True,
    "actions": [
        {
            "type": "search",
            "query": "archiveresult__papersdl__succeeded__end_ts__past_days:90",
        },
        {"type": "disable_plugins", "disable_plugins": ["papersdl"]},
    ],
}

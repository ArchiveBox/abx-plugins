"""Enable WhoSampled on new snapshots before capture settings are frozen."""

from abx_plugins.plugins.base.django import rule_id

NAME = "🎵 WhoSampled"
PK = rule_id(NAME)
DEFAULTS = {
    "name": NAME,
    "ref": "archivebox.core.models.Snapshot",
    "signal": "BEFORE_QUEUE",
    "enabled": False,
    # The hook waits for the completed files before checking audio duration.
    "actions": [
        {"type": "enable_plugins", "enable_plugins": ["whosampled"]},
    ],
}

import json

from abx_plugins.plugins.base.testing import get_plugin_dir
from abx_plugins.plugins.base.utils import load_config


def test_domain_limits_without_default():
    limits = {"sqlite.org": {"day:global": 1}}
    config = load_config(
        get_plugin_dir(__file__) / "config.json",
        environ={
            "BANDWIDTH_ENABLED": "false",
            "DOMAIN_RATE_LIMITS": json.dumps(limits),
        },
    )
    assert config.BANDWIDTH_ENABLED is False
    assert config.DOMAIN_RATE_LIMITS == limits

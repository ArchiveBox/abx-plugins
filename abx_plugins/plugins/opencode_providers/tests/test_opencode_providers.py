"""Check saved provider settings as loaded by dependent plugins."""

import json

import pytest

from abx_plugins.plugins.base.testing import get_plugin_dir
from abx_plugins.plugins.base.utils import load_config
from abx_plugins.plugins.opencode.runtime import configure_task_model


@pytest.mark.parametrize("plugin", ["autotag", "autosummary"])
def test_openai_compatible_model(plugin):
    providers = get_plugin_dir(__file__)
    properties = json.loads((providers / "config.json").read_text())["properties"]
    settings = {
        key: properties[key]["examples"][0]
        for key in ("OPENCODE_MODEL", "OPENAI_COMPATIBLE_BASE_URL")
    }
    config = load_config(
        providers.parent / plugin / "config.json",
        environ=settings,
        hydrate_binaries=False,
        hydrate_user_agent=False,
    )
    assert config.OPENCODE_MODEL == settings["OPENCODE_MODEL"]
    content = {}
    configure_task_model(content, vars(config), config.OPENCODE_MODEL)
    assert content["model"] == content["small_model"] == config.OPENCODE_MODEL
    provider, model = config.OPENCODE_MODEL.split("/", 1)
    entry = content["provider"][provider]
    assert entry["options"]["baseURL"] == settings["OPENAI_COMPATIBLE_BASE_URL"]
    assert model in entry["models"]

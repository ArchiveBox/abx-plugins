import json
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import get_hook_script


@pytest.fixture
def printables_hook():
    hook = get_hook_script(Path(__file__).parents[1], "on_Snapshot__*_printables.js")
    assert hook
    return hook


@pytest.fixture
def printables_url():
    return json.loads((Path(__file__).parents[1] / "screenshot.json").read_text())[
        "url"
    ]

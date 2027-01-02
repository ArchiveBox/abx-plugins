import json
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import get_hook_script


@pytest.fixture
def iiif_hook():
    hook = get_hook_script(
        Path(__file__).parents[1],
        "on_Snapshot__*_iiif.finite.bg.py",
    )
    assert hook
    return hook


@pytest.fixture
def manifest_url():
    return json.loads((Path(__file__).parents[1] / "screenshot.json").read_text())[
        "url"
    ]

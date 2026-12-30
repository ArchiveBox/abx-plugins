import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from abx_plugins.plugins.podcastlist.viewers import VIEWERS


def test_podcastlist_viewer():
    plugin = Path(__file__).resolve().parents[1]
    manifest = json.loads((plugin / "config.json").read_text())
    scenario = json.loads((plugin / "screenshot.json").read_text())
    page = scenario["app_page"]
    [viewer] = parse_qs(urlsplit(page["path"]).query)["viewer"]
    assert viewer == manifest["name"] == plugin.name
    assert VIEWERS[viewer]["title"] == scenario["view"] == manifest["title"]
    assert VIEWERS[viewer]["query"] == "filetype:podcast"
    assert page["source"] == f"templates/viewers/{viewer}.html"
    assert (plugin / page["source"]).is_file()

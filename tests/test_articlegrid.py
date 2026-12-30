"""Snapshot list view registration and preview assets."""

from pathlib import Path


def test_view_registration():
    plugin = Path(__file__).parents[1] / "abx_plugins/plugins/articlegrid"
    from abx_plugins.plugins.articlegrid.viewers import VIEWERS

    mode = VIEWERS["articlegrid"]
    assert not list(plugin.glob("on_*"))
    assert (plugin / "config.json").is_file()
    assert mode["title"] == "Articles"
    assert mode["query"] == "filetype:article"
    assert (plugin / "templates/icon.html").read_text().startswith("<svg")
    template = (plugin / "templates/viewers/articlegrid.html").read_text()
    assert 'snapshots_grid page filetype="article"' in template
    assert "articlegrid/articlegrid.css" in template
    assert (plugin / "static/articlegrid/articlegrid.css").is_file()
    assert "articlegrid/articlegrid.js" in template
    assert (plugin / "static/articlegrid/articlegrid.js").is_file()

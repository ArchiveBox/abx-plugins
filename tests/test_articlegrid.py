"""Snapshot list view registration and preview assets."""

from pathlib import Path


def test_view_registration():
    plugin = Path(__file__).parents[1] / "abx_plugins/plugins/articlegrid"
    mode = plugin / "templates/snapshot_list/articlegrid"
    assert not list(plugin.glob("on_*"))
    assert (plugin / "config.json").is_file()
    assert (mode / "title.txt").read_text().strip() == "Articles"
    assert (mode / "query.txt").read_text().strip() == "filetype:article"
    assert (mode / "icon.svg").read_text().startswith("<svg")
    template = (mode / "index.html").read_text()
    assert 'snapshots_grid page filetype="article"' in template
    assert "articlegrid/articlegrid.css" in template
    assert (plugin / "static/articlegrid/articlegrid.css").is_file()
    assert "articlegrid/articlegrid.js" in template
    assert (plugin / "static/articlegrid/articlegrid.js").is_file()

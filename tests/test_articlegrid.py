"""Articles is a collection view with no capture configuration."""

from pathlib import Path


def test_view_registration():
    plugin = Path(__file__).parents[1] / "abx_plugins/plugins/articlegrid"
    mode = plugin / "templates/snapshot_list/articlegrid"
    assert not (plugin / "config.json").exists()
    assert (mode / "title.txt").read_text().strip() == "Articles"
    assert (mode / "query.txt").read_text().strip() == "filetype:article"
    assert (mode / "icon.svg").read_text().startswith("<svg")
    template = (mode / "index.html").read_text()
    assert 'snapshots_grid page filetype="article"' in template
    assert "articlegrid/articlegrid.css" in template
    assert (plugin / "static/articlegrid/articlegrid.css").is_file()
    assert "articlegrid/articlegrid.js" in template
    assert (plugin / "static/articlegrid/articlegrid.js").is_file()

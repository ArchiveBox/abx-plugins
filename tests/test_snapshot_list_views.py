"""Collection templates use the native search results and detail viewer."""

import json
from pathlib import Path

import pytest

PLUGINS = Path(__file__).parents[1] / "abx_plugins/plugins"


@pytest.mark.parametrize(
    ("name", "title", "kind"),
    [
        ("musiclist", "Music", "music"),
        ("podcastlist", "Podcasts", "podcast"),
        ("pdfgrid", "PDFs", "paper"),
    ],
)
def test_snapshot_list_view(name, title, kind):
    plugin = PLUGINS / name
    mode = plugin / "templates/snapshot_list" / name
    assert (mode / "title.txt").read_text().strip() == title
    assert (mode / "icon.svg").read_text().startswith("<svg")
    query = (mode / "query.txt").read_text().strip()
    assert query.split()[0] == f"filetype:{kind}"
    template = (mode / "index.html").read_text()
    assert f'snapshot_files page filetype="{kind}"' in template
    if kind == "podcast":
        assert "plugins:podcast_archiver" in query
        assert 'related="ytdlp,podcast_archiver"' in template
    if kind == "paper":
        assert "paper.thumbnail" in template
        assert "paper.path|urlencode" in template
        assert "articlegrid/articlegrid.css" in template
    else:
        assert 'plugin_ui "musiclist" "musiclist/tracks"' in template
        plugin = PLUGINS / "musiclist"
        template = (plugin / "templates/musiclist/tracks.html").read_text()
        assert "track.raw_url" in template
        assert "{{ track.path|urlencode }}?preview=ytdlp" in template
    assert "?header=collapsed#" in template
    assert "data-snapshot-id" in template
    for ext in ("css", "js"):
        asset = f"{plugin.name}/{plugin.name}.{ext}"
        assert (plugin / "static" / asset).is_file()
        assert asset in template


def test_citation_graph_follows_papers():
    papers, graph = [
        json.loads((PLUGINS / name / "config.json").read_text())
        for name in ("papersdl", "citationgraph")
    ]
    assert graph["snapshot_output_group"] == papers["snapshot_output_group"]
    assert graph["snapshot_output_order"] == papers["snapshot_output_order"] + 1

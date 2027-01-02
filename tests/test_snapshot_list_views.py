"""Collection templates use the native search results and snapshot detail page."""

import json
from importlib import import_module
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from abx_plugins.plugins.base.testing import load_plugin_config

PLUGINS = Path(__file__).parents[1] / "abx_plugins/plugins"


@pytest.mark.parametrize(
    "mode",
    sorted(PLUGINS.glob("*/templates/viewers/*.html")),
    ids=lambda p: p.stem,
)
def test_library_view_has_marketplace_and_screenshot_metadata(mode):
    # Discover the views from their templates, as ArchiveBox does. Iterating
    # config.json alone would silently miss a plugin without a manifest.
    plugin = mode.parents[2]
    viewer = import_module(f"abx_plugins.plugins.{plugin.name}.viewers").VIEWERS[
        mode.stem
    ]
    config = load_plugin_config(plugin)
    assert not config.get("hidden")
    # Viewer-only plugins opt out. A plugin that also captures files must run
    # its snapshot hook to populate the collection.
    assert config.get("x-auto-run", True) is any(plugin.glob("on_Snapshot__*"))
    assert config["description"].strip()
    assert (plugin / "README.md").read_text().strip()
    assert (plugin / "templates/icon.html").read_text().startswith("<svg")
    recipe = json.loads((plugin / "screenshot.json").read_text())
    assert config["title"] == recipe["view"] == viewer["title"]
    page = recipe["app_page"]
    assert plugin / page["source"] == mode
    assert page["wait_for_selector"]
    assert page["urls"] and all(url.startswith("https://") for url in page["urls"])
    assert page["plugins"] and all(
        (PLUGINS / name / "config.json").is_file() for name in page["plugins"]
    )
    url = urlsplit(page["path"])
    assert url.path == "/admin/core/snapshot/"
    # A viewer scopes the results even when opened from an empty search.
    if "query" in viewer:
        assert viewer["query"].strip()
    assert parse_qs(url.query, keep_blank_values=True) == {"viewer": [mode.stem]}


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
    viewer = import_module(f"abx_plugins.plugins.{name}.viewers").VIEWERS[name]
    mode = plugin / "templates/viewers" / f"{name}.html"
    assert viewer["title"] == title
    assert (plugin / "templates/icon.html").read_text().startswith("<svg")
    query = viewer["query"]
    assert query == f"filetype:{kind}"
    template = mode.read_text()
    assert f'snapshot_files page filetype="{kind}"' in template
    if kind == "paper":
        script = (plugin / "static/pdfgrid/pdfgrid.js").read_text()
        assert "files['pdftoppm/' + path + '.png']" in script
        assert "select(files" in script and "ScholarlyArticle" in script
        assert "discussions/" not in script and "loadPosts" not in script
        assert "works.json" not in template + script
        assert "paper.path|urlencode" in template
        assert "articlegrid/articlegrid.css" in template
    else:
        media = "ytdlp,podcast_archiver" if kind == "podcast" else "ytdlp"
        assert (
            f'related="{media},screenshot,chrome_extension_screenshot,chrome_extension_viewport,favicon"'
            in template
        )
        assert 'plugin_ui "musiclist" "musiclist/tracks"' in template
        assert ("playback_speed=True" in template) == (kind == "podcast")
        plugin = PLUGINS / "musiclist"
        template = (plugin / "templates/musiclist/tracks.html").read_text()
        assert "track.raw_url" in template
        assert "{{ track.path|urlencode }}?preview=1&amp;card=ytdlp" in template
    assert "?header=collapsed#" in template
    assert "data-snapshot-id" in template
    assert template.count('name="_selected_action"') == 1
    assert 'data-snapshot-select="select-' in template
    for ext in ("css", "js"):
        asset = f"{plugin.name}/{plugin.name}.{ext}"
        assert (plugin / "static" / asset).is_file()
        assert asset in template


def test_audio_player_stays_inside_the_swapped_results():
    plugin = PLUGINS / "musiclist"
    template = (plugin / "templates/musiclist/tracks.html").read_text()
    css = (plugin / "static/musiclist/musiclist.css").read_text()
    # Music and Podcasts share this footer. The library owns the sidebar
    # and mobile progress monitor even while a track is playing.
    assert (
        template.index("<abx-musiclist>")
        < template.index('class="music-albums"')
        < template.index('class="music-footer"')
        < template.index('class="music-player"')
        < template.index("</abx-musiclist>")
    )
    # A content-height result box leaves the player under the last track
    # on a short album, even if the footer itself is sticky.
    assert "align-self: stretch" in css
    assert "position: sticky" in css
    assert "{% if playback_speed %}" in template
    # Slider positions interpolate between the labeled rates so a listener
    # can choose intermediate speeds as well as the common quarter steps.
    script = (plugin / "static/musiclist/musiclist.js").read_text()
    assert 'min="0" max="10" step="any" value="1"' in template
    assert "[0.5, 1, 1.25, 1.5, 1.75, 2, 2.25, 2.5, 3, 3.5, 4]" in script
    assert 'class="music-volume-slider"' in template
    assert "position: fixed" not in css
    assert "#container" not in css
    assert "#progress-monitor" not in css


def test_citation_graph_follows_papers():
    papers, graph = (
        json.loads((PLUGINS / name / "config.json").read_text())
        for name in ("papersdl", "citationgraph")
    )
    assert graph["snapshot_output_group"] == papers["snapshot_output_group"]
    assert graph["snapshot_output_order"] == papers["snapshot_output_order"] + 1

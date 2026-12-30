"""Snapshot list view registration and preview assets."""

from pathlib import Path


def test_view_registration():
    plugin = Path(__file__).parents[1] / "abx_plugins/plugins/vidgrid"
    from abx_plugins.plugins.vidgrid.viewers import VIEWERS

    mode = VIEWERS["vidgrid"]
    assert not list(plugin.glob("on_*"))
    assert (plugin / "config.json").is_file()
    assert mode["title"] == "Video Grid"
    assert mode["query"] == "filetype:video"
    assert (plugin / "templates/icon.html").read_text().startswith("<svg")
    assert (
        'snapshot_files page filetype="video" order_by="-size" per_snapshot=1'
        in (plugin / "templates/viewers/vidgrid.html").read_text()
    )
    template = (plugin / "templates/viewers/vidgrid.html").read_text()
    assert "data-snapshot-rows" in template
    assert "video.raw_url" in template
    assert "{% snapshot_detail_url video.snapshot %}?header=collapsed#" in template
    assert "{{ video.path|urlencode }}?preview=1&amp;card=ytdlp" in template
    assert "aria-label=\"{% translate 'Open video' %}\"" in template
    assert "<svg" not in template
    for name in ("vidgrid.css", "vidgrid.js"):
        assert (plugin / "static" / "vidgrid" / name).is_file()
        assert f'static "vidgrid/{name}"' in template

"""Snapshot list view registration and preview assets."""

from pathlib import Path


def test_view_registration():
    plugin = Path(__file__).parents[1] / "abx_plugins/plugins/vidgrid"
    mode = plugin / "templates/snapshot_list/vidgrid"
    assert not list(plugin.glob("on_*"))
    assert (plugin / "config.json").is_file()
    assert (mode / "title.txt").read_text().strip() == "Video Grid"
    assert (mode / "query.txt").read_text().strip() == "filetype:video"
    assert (mode / "icon.svg").read_text().startswith("<svg")
    assert (
        'snapshot_files page filetype="video" order_by="-size" per_snapshot=1'
        in (mode / "index.html").read_text()
    )
    template = (mode / "index.html").read_text()
    assert "data-snapshot-rows" in template
    assert "video.raw_url" in template
    assert "{% snapshot_detail_url video.snapshot %}?header=collapsed#" in template
    assert "{{ video.path|urlencode }}?preview=ytdlp" in template
    assert "aria-label=\"{% translate 'Open video' %}\"" in template
    assert "<svg" not in template
    for name in ("vidgrid.css", "vidgrid.js"):
        assert (plugin / "static" / "vidgrid" / name).is_file()
        assert f'static "vidgrid/{name}"' in template
